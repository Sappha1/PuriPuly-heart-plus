from __future__ import annotations

import copy
import json
import locale
import math
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit, urlunsplit

from puripuly_heart.config.audio_host_api import (
    WINDOWS_DIRECTSOUND_HOST_API,
    WINDOWS_WASAPI_COMPATIBILITY_HOST_API,
)
from puripuly_heart.config.llm_profiles import (
    OPENROUTER_FALLBACK_SELECTION_ALIAS_DEEPSEEK_V4_FLASH,
    OPENROUTER_FALLBACK_SELECTION_ALIAS_DEEPSEEK_V4_FLASH_CHINA,
    OPENROUTER_FALLBACK_SELECTION_ALIAS_NONE,
    OPENROUTER_FALLBACK_SELECTION_ALIAS_QWEN35_FLASH,
    LEGACY_OPENROUTER_MODEL_DEEPSEEK_V4_FLASH,
    OPENROUTER_MODEL_DEEPSEEK_V4_FLASH,
    OPENROUTER_SELECTION_ALIAS_DEEPSEEK_V4_FLASH_BYOK,
    OPENROUTER_SELECTION_ALIAS_DEEPSEEK_V4_FLASH_MANAGED,
    OPENROUTER_SELECTION_ALIAS_GEMMA4_BYOK,
    OPENROUTER_SELECTION_ALIAS_GEMMA4_MANAGED,
    OPENROUTER_SELECTION_ALIAS_QWEN35_FLASH_BYOK,
    OPENROUTER_SELECTION_ALIAS_QWEN35_FLASH_MANAGED,
    get_openrouter_llm_profile,
    get_openrouter_selection_alias_for_model_and_source,
    normalize_openrouter_fallback_selection_alias,
    openrouter_alias_for_fields,
)
from puripuly_heart.ui.overlay_calibration import OverlayCalibration

SETTINGS_SCHEMA_VERSION = 29
STT_INTERNAL_SAMPLE_RATE_HZ = 16000
DEFAULT_DESKTOP_AUDIO_VAD_HANGOVER_MS = 500
MAX_CUSTOM_VOCAB_TERMS = 100
DEFAULT_OPENROUTER_BROKER_BASE_URL = ""
REFERRAL_ID_LENGTH = 6
REFERRAL_ID_ALPHABET = frozenset("23456789ABCDEFGHJKMNPQRSTUVWXYZ")
OVERLAY_TARGET_STEAMVR = "steamvr"
OVERLAY_TARGET_DESKTOP = "desktop"
OVERLAY_TARGET_VALUES = frozenset({OVERLAY_TARGET_STEAMVR, OVERLAY_TARGET_DESKTOP})
DESKTOP_FLET_MIN_WIDTH = 480
DESKTOP_FLET_MIN_HEIGHT = 160
DESKTOP_FLET_DEFAULT_TEXT_SCALE = 1.0
DESKTOP_FLET_MIN_TEXT_SCALE = 0.75
DESKTOP_FLET_MAX_TEXT_SCALE = 1.5
DESKTOP_FLET_DEFAULT_BACKGROUND_ALPHA = 0.01
DESKTOP_FLET_MIN_BACKGROUND_ALPHA = 0.01
DESKTOP_FLET_MAX_BACKGROUND_ALPHA = 1.0
DESKTOP_FLET_MIN_OUTLINE_WIDTH = 0.5
DESKTOP_FLET_MAX_OUTLINE_WIDTH = 8.0
DESKTOP_FLET_SIZE_PRESET_ORDER = ("tiny", "xsmall", "small", "medium", "large", "xlarge")
DESKTOP_FLET_SIZE_PRESET_DISPLAY_ORDER = tuple(reversed(DESKTOP_FLET_SIZE_PRESET_ORDER))
DESKTOP_FLET_DEFAULT_SIZE_PRESET = "xsmall"
DESKTOP_FLET_SIZE_PRESETS: dict[str, tuple[int, int]] = {
    "tiny": (640, 160),
    "xsmall": (960, 240),
    "small": (1152, 288),
    "medium": (1344, 336),
    "large": (1600, 400),
    "xlarge": (1792, 448),
}
DESKTOP_FLET_DEFAULT_WIDTH = DESKTOP_FLET_SIZE_PRESETS[DESKTOP_FLET_DEFAULT_SIZE_PRESET][0]
DESKTOP_FLET_DEFAULT_HEIGHT = DESKTOP_FLET_SIZE_PRESETS[DESKTOP_FLET_DEFAULT_SIZE_PRESET][1]
# r380: ships EMPTY. This used to seed every new install with two personal
# names lifted from the author's own contacts — private data sitting in a
# public repository since the first release, and meaningless vocabulary for
# anybody else. Custom vocabulary is something a user adds for the people THEY
# talk to; there is no sensible global default.
DEFAULT_CUSTOM_VOCAB_TERMS: dict[str, tuple[str, ...]] = {
    "ko": (),
    "en": (),
    "zh-CN": (),
    "ja": (),
}
LEGACY_QWEN_DEFAULT_PROMPT = (
    "VRChat social voice chat interpretation. Use spoken, conversational language and mirror "
    "the speaker's tone and formality. Fix voice recognition errors like missing punctuation "
    "and typos."
)
LOCAL_LLM_RESERVED_EXTRA_BODY_KEYS = frozenset(
    {
        "model",
        "messages",
        "stream",
        "tools",
        "tool_choice",
        "functions",
        "function_call",
        "max_tokens",
    }
)
LOCAL_LLM_SENSITIVE_EXTRA_BODY_KEYS = frozenset(
    {"api_key", "authorization", "headers", "token", "secret", "password"}
)


def _default_local_llm_extra_body() -> dict[str, object]:
    return {"reasoning_effort": "none"}


def _default_custom_terms() -> dict[str, list[str]]:
    return {language: list(terms) for language, terms in DEFAULT_CUSTOM_VOCAB_TERMS.items()}


def normalize_owned_referral_id(value: object) -> str | None:
    """Normalize an owned Referral ID for app persistence/display, or return None."""

    if not isinstance(value, str):
        return None
    normalized = value.strip().upper()
    if len(normalized) != REFERRAL_ID_LENGTH:
        return None
    if any(char not in REFERRAL_ID_ALPHABET for char in normalized):
        return None
    return normalized


class STTProviderName(str, Enum):
    LOCAL_QWEN = "local_qwen"
    LOCAL_PARAKEET_V3 = "local_parakeet_v3"
    LOCAL_PARAKEET_JAPANESE = "local_parakeet_ja"
    DEEPGRAM = "deepgram"
    QWEN_ASR = "qwen_asr"
    SONIOX = "soniox"
    # Gemini 3.5 Transcribe Live: free tier with a Google AI Studio key
    GEMINI_TRANSCRIBE = "gemini_transcribe"
    # ElevenLabs Scribe v3 Realtime (own ElevenLabs key)
    ELEVENLABS_SCRIBE = "elevenlabs_scribe"
    # any OpenAI/Whisper-compatible /audio/transcriptions server
    CUSTOM_STT = "custom_stt"
    GOOGLE_STT = "google_stt"
    WHISPER = "whisper"


class LLMProviderName(str, Enum):
    GEMINI = "gemini"
    OPENROUTER = "openrouter"
    QWEN = "qwen"
    DEEPSEEK = "deepseek"
    OPENAI = "openai"
    LOCAL_LLM = "local_llm"
    DEEPL = "deepl"
    GOOGLE_TRANSLATE = "google_translate"
    BING = "bing"
    PAPAGO = "papago"
    INDEX_TRANSLATE = "index_translate"


class SecretsBackend(str, Enum):
    KEYRING = "keyring"
    ENCRYPTED_FILE = "encrypted_file"


class QwenRegion(str, Enum):
    BEIJING = "beijing"
    SINGAPORE = "singapore"


class GeminiLLMModel(str, Enum):
    # Member names are the stable internal keys; the values follow Google's
    # current models. 3 Flash (preview) -> 3.8 Flash; 3.1 Flash-Lite shuts
    # down 2027-05-07 -> 3.5 Flash-Lite. Saved older ids migrate in
    # _parse_gemini_llm_model.
    GEMINI_3_FLASH = "gemini-3.8-flash"
    GEMINI_31_FLASH_LITE = "gemini-3.5-flash-lite"


class QwenLLMModel(str, Enum):
    QWEN_35_FLASH = "qwen3.5-flash"
    QWEN_35_PLUS = "qwen3.5-plus"


class DeepSeekLLMModel(str, Enum):
    # DeepSeek now documents "deepseek-flash" (served by V4.1 Flash); the old
    # "deepseek-v4-flash" name is only kept as a legacy alias on their side.
    DEEPSEEK_V4_FLASH = "deepseek-flash"
    DEEPSEEK_V4_PRO = "deepseek-v4-pro"


class OpenAILLMModel(str, Enum):
    GPT_6_LUNA = "gpt-6-luna"
    GPT_61_SOL = "gpt-6.1-sol"


class LocalLLMBackend(str, Enum):
    OLLAMA = "ollama"


class OpenRouterLLMModel(str, Enum):
    GEMMA_4_26B_A4B_IT = "google/gemma-4-26b-a4b-it"
    QWEN_35_FLASH_02_23 = "qwen/qwen3.5-flash-02-23"
    DEEPSEEK_V4_FLASH = OPENROUTER_MODEL_DEEPSEEK_V4_FLASH


class OpenRouterRoutingMode(str, Enum):
    LATENCY = "latency"
    PARASAIL_FIRST = "parasail_first"
    NOVITA_FIRST = "novita_first"


class OpenRouterProviderRouting(str, Enum):
    DEFAULT = "default"
    DEEPSEEK_ONLY = "deepseek_only"


class OpenRouterCredentialSource(str, Enum):
    NONE = "none"
    MANAGED = "managed"
    BYOK = "byok"


class OpenRouterSelectionAlias(str, Enum):
    GEMMA4_MANAGED = OPENROUTER_SELECTION_ALIAS_GEMMA4_MANAGED
    GEMMA4_BYOK = OPENROUTER_SELECTION_ALIAS_GEMMA4_BYOK
    QWEN35_FLASH_MANAGED = OPENROUTER_SELECTION_ALIAS_QWEN35_FLASH_MANAGED
    QWEN35_FLASH_BYOK = OPENROUTER_SELECTION_ALIAS_QWEN35_FLASH_BYOK
    DEEPSEEK_V4_FLASH_MANAGED = OPENROUTER_SELECTION_ALIAS_DEEPSEEK_V4_FLASH_MANAGED
    DEEPSEEK_V4_FLASH_BYOK = OPENROUTER_SELECTION_ALIAS_DEEPSEEK_V4_FLASH_BYOK


class OpenRouterFallbackSelectionAlias(str, Enum):
    NONE = OPENROUTER_FALLBACK_SELECTION_ALIAS_NONE
    QWEN35_FLASH = OPENROUTER_FALLBACK_SELECTION_ALIAS_QWEN35_FLASH
    DEEPSEEK_V4_FLASH = OPENROUTER_FALLBACK_SELECTION_ALIAS_DEEPSEEK_V4_FLASH
    DEEPSEEK_V4_FLASH_CHINA = OPENROUTER_FALLBACK_SELECTION_ALIAS_DEEPSEEK_V4_FLASH_CHINA


class TranslationModel(str, Enum):
    GEMMA4 = "gemma4"
    DEEPSEEK_V4_FLASH = "deepseek_v4_flash"
    DEEPSEEK_V4_PRO = "deepseek_v4_pro"
    GPT_6_LUNA = "gpt6_luna"
    GPT_61_SOL = "gpt61_sol"
    GEMINI_3_FLASH = "gemini3_flash"
    GEMINI_31_FLASH_LITE = "gemini31_flash_lite"
    QWEN_35_PLUS = "qwen35_plus"
    LOCAL_LLM = "local_llm"
    DEEPL = "deepl"
    GOOGLE_TRANSLATE = "google_translate"
    BING = "bing"
    PAPAGO = "papago"
    # free model on bilibili's public endpoint, no API key
    INDEX_TRANSLATE = "index_translate"


class TranslationConnection(str, Enum):
    MANAGED = "managed"
    MANAGED_CHINA = "managed_china"
    OPENROUTER = "openrouter"
    OFFICIAL_BYOK = "official_byok"
    OLLAMA = "ollama"
    FREE_WEB = "free_web"


@dataclass(slots=True)
class TranslationSettings:
    model: TranslationModel = TranslationModel.GOOGLE_TRANSLATE
    connection: TranslationConnection = TranslationConnection.FREE_WEB
    connection_history: dict[str, TranslationConnection] = field(
        default_factory=lambda: _default_translation_connection_history()
    )

    def validate(self) -> None:
        if not isinstance(self.model, TranslationModel):
            raise ValueError("invalid translation model")
        if not isinstance(self.connection, TranslationConnection):
            raise ValueError("invalid translation connection")
        if self.connection not in _supported_translation_connections(self.model):
            raise ValueError("translation connection is not supported for model")
        if not isinstance(self.connection_history, dict):
            raise ValueError("translation connection_history must be a dict")
        stale_history_models: list[str] = []
        for model_value, connection in self.connection_history.items():
            model = _parse_translation_model(model_value)
            if model is None:
                raise ValueError("invalid translation connection_history model")
            if not isinstance(connection, TranslationConnection):
                raise ValueError("invalid translation connection_history connection")
            if connection not in _supported_translation_connections(model):
                # Self-heal instead of raising: a history entry for a RETIRED
                # connection (e.g. the removed MANAGED flow) is stale data, not
                # a programming error — raising here crashed fresh installs at
                # startup with no way for the user to recover.
                stale_history_models.append(model_value)
        for model_value in stale_history_models:
            del self.connection_history[model_value]


# MANAGED / MANAGED_CHINA retired 2026-07-17: the "managed free key" flow
# depended on a third-party Discord-verified allowance service this app does
# not run.
# Existing configs with connection=managed migrate automatically: the
# normalizer falls back to the first supported connection (OpenRouter BYOK).
TRANSLATION_CONNECTIONS_BY_MODEL: dict[TranslationModel, tuple[TranslationConnection, ...]] = {
    TranslationModel.GEMMA4: (
        TranslationConnection.OPENROUTER,
    ),
    TranslationModel.DEEPSEEK_V4_FLASH: (
        TranslationConnection.OPENROUTER,
        TranslationConnection.OFFICIAL_BYOK,
    ),
    TranslationModel.DEEPSEEK_V4_PRO: (TranslationConnection.OFFICIAL_BYOK,),
    TranslationModel.GPT_6_LUNA: (TranslationConnection.OFFICIAL_BYOK,),
    TranslationModel.GPT_61_SOL: (TranslationConnection.OFFICIAL_BYOK,),
    TranslationModel.GEMINI_3_FLASH: (TranslationConnection.OFFICIAL_BYOK,),
    TranslationModel.GEMINI_31_FLASH_LITE: (TranslationConnection.OFFICIAL_BYOK,),
    TranslationModel.QWEN_35_PLUS: (TranslationConnection.OFFICIAL_BYOK,),
    TranslationModel.LOCAL_LLM: (TranslationConnection.OLLAMA,),
    TranslationModel.DEEPL: (TranslationConnection.OFFICIAL_BYOK,),
    TranslationModel.GOOGLE_TRANSLATE: (TranslationConnection.FREE_WEB,),
    TranslationModel.BING: (TranslationConnection.FREE_WEB,),
    TranslationModel.PAPAGO: (TranslationConnection.FREE_WEB,),
    TranslationModel.INDEX_TRANSLATE: (TranslationConnection.FREE_WEB,),
}
TRANSLATION_CONNECTION_PRIORITY: tuple[TranslationConnection, ...] = (
    TranslationConnection.OPENROUTER,
    TranslationConnection.OFFICIAL_BYOK,
)


def supported_translation_connections(
    model: TranslationModel,
) -> tuple[TranslationConnection, ...]:
    return TRANSLATION_CONNECTIONS_BY_MODEL[model]


def default_translation_connection(model: TranslationModel) -> TranslationConnection:
    supported_connections = supported_translation_connections(model)
    for connection in TRANSLATION_CONNECTION_PRIORITY:
        if connection in supported_connections:
            return connection
    return supported_connections[0]


def _supported_translation_connections(
    model: TranslationModel,
) -> tuple[TranslationConnection, ...]:
    return supported_translation_connections(model)


def _default_translation_connection(model: TranslationModel) -> TranslationConnection:
    return default_translation_connection(model)


def _default_translation_connection_history() -> dict[str, TranslationConnection]:
    # NEVER hardcode a connection here — this factory shipping a retired
    # MANAGED entry crashed every FRESH install at first run (r259-r264:
    # "translation connection_history connection is not supported").
    return {
        TranslationModel.GEMMA4.value: default_translation_connection(TranslationModel.GEMMA4)
    }


def _parse_translation_model(value: object) -> TranslationModel | None:
    if isinstance(value, TranslationModel):
        return value
    if isinstance(value, str):
        normalized = value.strip()
        try:
            return TranslationModel(normalized)
        except ValueError:
            pass
    return None


def _parse_translation_connection(value: object) -> TranslationConnection | None:
    if isinstance(value, TranslationConnection):
        return value
    if isinstance(value, str):
        normalized = value.strip()
        try:
            return TranslationConnection(normalized)
        except ValueError:
            pass
    return None


def _parse_translation_connection_history(value: object) -> dict[str, TranslationConnection]:
    if not isinstance(value, dict):
        return {}

    history: dict[str, TranslationConnection] = {}
    for raw_model, raw_connection in value.items():
        model = _parse_translation_model(raw_model)
        connection = _parse_translation_connection(raw_connection)
        if model is None or connection is None:
            continue
        if connection not in _supported_translation_connections(model):
            continue
        history[model.value] = connection
    return history


def _normalize_translation_settings(
    *,
    model: TranslationModel | None,
    connection: TranslationConnection | None,
    history: object = None,
) -> TranslationSettings:
    normalized_model = model or TranslationModel.GEMMA4
    normalized_history = _parse_translation_connection_history(history)
    if connection not in _supported_translation_connections(normalized_model):
        connection = _default_translation_connection(normalized_model)
    normalized_history[normalized_model.value] = connection
    return TranslationSettings(
        model=normalized_model,
        connection=connection,
        connection_history=normalized_history,
    )


def _translation_data_has_valid_model(value: object) -> bool:
    return isinstance(value, dict) and _parse_translation_model(value.get("model")) is not None


def _translation_connection_from_openrouter_source(
    selected_source: OpenRouterCredentialSource,
    *,
    model: TranslationModel,
    provider_routing: OpenRouterProviderRouting = OpenRouterProviderRouting.DEFAULT,
) -> TranslationConnection:
    if selected_source == OpenRouterCredentialSource.MANAGED:
        if (
            model == TranslationModel.DEEPSEEK_V4_FLASH
            and provider_routing == OpenRouterProviderRouting.DEEPSEEK_ONLY
        ):
            return TranslationConnection.MANAGED_CHINA
        return TranslationConnection.MANAGED
    if selected_source == OpenRouterCredentialSource.BYOK:
        return TranslationConnection.OPENROUTER
    return _default_translation_connection(model)


def _history_connection_or_default(
    model: TranslationModel,
    history: dict[str, TranslationConnection],
) -> TranslationConnection:
    connection = history.get(model.value)
    if connection in _supported_translation_connections(model):
        return connection
    return _default_translation_connection(model)


def _translation_settings_to_dict(settings: TranslationSettings) -> dict[str, Any]:
    return {
        "model": settings.model.value,
        "connection": settings.connection.value,
        "connection_history": {
            model: connection.value for model, connection in settings.connection_history.items()
        },
    }


def _default_translation_settings_dict() -> dict[str, Any]:
    return {
        "model": TranslationModel.GEMMA4.value,
        "connection": TranslationConnection.MANAGED.value,
        "connection_history": {
            TranslationModel.GEMMA4.value: TranslationConnection.MANAGED.value,
        },
    }


def _translation_settings_is_exact_default(settings: TranslationSettings) -> bool:
    return _translation_settings_to_dict(settings) == _default_translation_settings_dict()


@dataclass(slots=True)
class LanguagePreset:
    source_language: str = "en"
    target_languages: list[str] = field(default_factory=lambda: ["zh-CN"])
    peer_source_language: str = ""
    peer_target_language: str = ""
    # Extra "their language" slots (the unified view's "+") — per-preset, like
    # extra text targets. Old configs simply parse these as empty.
    extra_peer_sources: list[str] = field(default_factory=list)
    extra_peer_targets: list[str] = field(default_factory=list)
    # Per-tab STT model pins ("" = follow the global provider setting).
    stt_provider: str = ""
    peer_stt_provider: str = ""

    @property
    def primary_target(self) -> str:
        return self.target_languages[0] if self.target_languages else "en"

    @property
    def extra_targets(self) -> list[str]:
        return self.target_languages[1:] if len(self.target_languages) > 1 else []


@dataclass(slots=True)
class LanguageSettings:
    # NOTE: older builds defaulted source="ko" and peer_target="ko".
    # The literal peer_target default was invisible in the UI and pinned fresh
    # installs to Korean peer translations forever (migrations only fix OLD
    # files — a fresh install starts at the current schema version and keeps
    # whatever the dataclass says). peer_target must default to "" (follow the
    # source/"You Speak" language).
    source_language: str = "en"
    target_language: str = "zh-CN"
    peer_source_language: str = "zh-CN"
    peer_target_language: str = ""
    # "Auto detect voice" (dashboard options menu): incoming peer VOICE is
    # language-auto-detected instead of assumed to be peer_source_language.
    # The concrete peer_source_language ("Target language" card) still drives
    # the typed-message target in the unified view — only voice recognition
    # and translation sourcing go auto.
    auto_detect_peer_voice: bool = False
    # With auto-detect on, drop peer speech detected as the user's OWN source
    # language (their own voice bleeding through the call). Opt-in (r295).
    auto_detect_ignore_own: bool = False
    # Drop non-lexical filler speech ("hmm", "uh", "嗯") from both voice
    # channels before translation. Default ON (r602).
    ignore_fillers: bool = True
    # Last target the user picked while "Separate text translation" was ON.
    # The unified mirror overwrites target_language, so this remembers the
    # separate-mode preference and restores it when the user switches back.
    separate_target_language: str = ""
    recent_source_languages: list[str] = field(default_factory=lambda: ["en", "zh-CN", "ja"])
    recent_target_languages: list[str] = field(default_factory=lambda: ["en", "zh-CN", "ja"])
    presets: list[LanguagePreset] = field(default_factory=lambda: [
        LanguagePreset(source_language="en", target_languages=["zh-CN"],
                       peer_source_language="zh-CN"),
        LanguagePreset(source_language="en", target_languages=["ja"],
                       peer_source_language="ja"),
        LanguagePreset(source_language="en", target_languages=["ko"],
                       peer_source_language="ko"),
    ])
    active_preset: int = 0

    def validate(self) -> None:
        if not self.source_language:
            raise ValueError("source_language must be non-empty")
        if not self.target_language:
            raise ValueError("target_language must be non-empty")

    @property
    def voice_peer_source_language(self) -> str:
        """Peer VOICE recognition/translation source. Empty (= auto-detect)
        when 'Auto detect voice' is on; otherwise the concrete peer language.
        Feed THIS to the hub/STT — peer_source_language itself stays concrete
        because the unified typed-message target mirrors it."""
        return "" if self.auto_detect_peer_voice else self.peer_source_language

    @property
    def effective_peer_source(self) -> str:
        return self.voice_peer_source_language or self.source_language

    @property
    def effective_peer_target(self) -> str:
        # Peer voice translates into YOUR language (source / "You Speak") by default,
        # not your outbound target. See Hub._target_language_for.
        return self.peer_target_language or self.source_language


@dataclass(slots=True)
class AudioSettings:
    internal_sample_rate_hz: int = STT_INTERNAL_SAMPLE_RATE_HZ
    internal_channels: int = 1
    ring_buffer_ms: int = 500
    input_host_api: str = WINDOWS_WASAPI_COMPATIBILITY_HOST_API
    input_device: str = ""

    def validate(self) -> None:
        if self.internal_sample_rate_hz != STT_INTERNAL_SAMPLE_RATE_HZ:
            raise ValueError(f"internal_sample_rate_hz must be {STT_INTERNAL_SAMPLE_RATE_HZ}")
        if self.internal_channels != 1:
            raise ValueError("internal_channels must be 1 (mono)")
        if self.ring_buffer_ms <= 0:
            raise ValueError("ring_buffer_ms must be > 0")
        if self.input_host_api is None:
            raise ValueError("input_host_api must be a string")
        if self.input_device is None:
            raise ValueError("input_device must be a string")


@dataclass(slots=True)
class DesktopAudioSettings:
    output_device: str = ""
    vad_speech_threshold: float = 0.8
    vad_hangover_ms: int = DEFAULT_DESKTOP_AUDIO_VAD_HANGOVER_MS
    vad_pre_roll_ms: int = 500
    # Boost quiet loopback audio to a stable internal level before detection
    # (playback volume is untouched). Default ON (r299).
    auto_gain: bool = True

    def validate(self) -> None:
        if self.output_device is None:
            raise ValueError("output_device must be a string")
        if not (0.0 <= self.vad_speech_threshold <= 1.0):
            raise ValueError("vad_speech_threshold must be in 0.0..1.0")
        if self.vad_hangover_ms < 0:
            raise ValueError("vad_hangover_ms must be >= 0")
        if self.vad_pre_roll_ms < 0:
            raise ValueError("vad_pre_roll_ms must be >= 0")


@dataclass(slots=True)
class STTSettings:
    drain_timeout_s: float = 2.0
    vad_speech_threshold: float = 0.35
    low_latency_mode: bool = True
    low_latency_vad_hangover_ms: int = 600
    low_latency_merge_gap_ms: int = 600
    low_latency_spec_retry_max: int = 10
    custom_vocabulary_enabled: bool = True
    custom_terms: dict[str, list[str]] = field(default_factory=_default_custom_terms)
    # Drop very low-confidence local-model transcripts (garbage from noise/silence).
    # Turn off if it's discarding short real words like "对" / "好的".
    local_low_confidence_filter: bool = True
    # Spectral noise gate on the mic before recognition — for steady noise
    # (fans/AC) that makes the local model hallucinate. Opt-in (r298).
    mic_denoise: bool = False
    # Boost a quiet microphone to a stable internal level before recognition
    # (what you hear/send to VRChat is untouched). Default ON (r305).
    mic_auto_gain: bool = True
    # r318: tag incoming voices (Speaker 1/2/... + named enrollment). Local only.
    speaker_id: bool = True

    def validate(self) -> None:
        if not isinstance(self.local_low_confidence_filter, bool):
            self.local_low_confidence_filter = True
        if not isinstance(self.mic_denoise, bool):
            self.mic_denoise = False
        if not isinstance(self.mic_auto_gain, bool):
            self.mic_auto_gain = True
        if not isinstance(self.speaker_id, bool):
            self.speaker_id = True
        if self.drain_timeout_s <= 0:
            raise ValueError("drain_timeout_s must be > 0")
        if not (0.0 <= self.vad_speech_threshold <= 1.0):
            raise ValueError("vad_speech_threshold must be in 0.0..1.0")
        if self.low_latency_vad_hangover_ms < 0:
            raise ValueError("low_latency_vad_hangover_ms must be >= 0")
        if self.low_latency_merge_gap_ms < 0:
            raise ValueError("low_latency_merge_gap_ms must be >= 0")
        if self.low_latency_spec_retry_max < 0:
            raise ValueError("low_latency_spec_retry_max must be >= 0")
        if not isinstance(self.custom_vocabulary_enabled, bool):
            raise ValueError("custom_vocabulary_enabled must be a bool")
        if not isinstance(self.custom_terms, dict):
            raise ValueError("custom_terms must be a dict[str, list[str]]")
        for language, terms in self.custom_terms.items():
            if not isinstance(language, str):
                raise ValueError("custom_terms keys must be strings")
            if not isinstance(terms, list):
                raise ValueError("custom_terms values must be lists of strings")
            for term in terms:
                if not isinstance(term, str):
                    raise ValueError("custom_terms values must be lists of strings")


@dataclass(slots=True)
class DeepgramSTTSettings:
    model: str = "nova-3"

    def validate(self) -> None:
        if not self.model:
            raise ValueError("model must be non-empty")


@dataclass(slots=True)
class QwenASRSTTSettings:
    model: str = "qwen3-asr-flash-realtime"
    endpoint: str = "wss://dashscope.aliyuncs.com/api-ws/v1/realtime"

    def validate(self) -> None:
        if not self.model:
            raise ValueError("model must be non-empty")
        if not self.endpoint:
            raise ValueError("endpoint must be non-empty")


@dataclass(slots=True)
class SonioxSTTSettings:
    model: str = "stt-rt-v6"
    endpoint: str = "wss://stt-rt.soniox.com/transcribe-websocket"
    keepalive_interval_s: float = 10.0
    trailing_silence_ms: int = 100

    def validate(self) -> None:
        if not self.model:
            raise ValueError("model must be non-empty")
        if not self.endpoint:
            raise ValueError("endpoint must be non-empty")
        if self.keepalive_interval_s <= 0:
            raise ValueError("keepalive_interval_s must be > 0")
        if self.trailing_silence_ms < 0:
            raise ValueError("trailing_silence_ms must be >= 0")


@dataclass(slots=True)
class WhisperSTTSettings:
    model: str = "large-v3-turbo"
    device: str = "cpu"

    def validate(self) -> None:
        from puripuly_heart.providers.stt.whisper_stt import WHISPER_MODELS
        if self.model not in WHISPER_MODELS:
            raise ValueError(f"unknown whisper model: {self.model!r}")


@dataclass(slots=True)
class PeerQwenASRSTTSettings:
    model: str | None = None
    region: QwenRegion | None = None

    def validate(self) -> None:
        if self.model is not None and not self.model:
            raise ValueError("peer qwen asr model override must be non-empty")
        if self.region is not None and not isinstance(self.region, QwenRegion):
            raise ValueError("invalid peer qwen asr region")


@dataclass(slots=True)
class PeerSonioxSTTSettings:
    model: str | None = None
    endpoint: str | None = None
    keepalive_interval_s: float | None = None
    trailing_silence_ms: int | None = None

    def validate(self) -> None:
        if self.model is not None and not self.model:
            raise ValueError("peer soniox model override must be non-empty")
        if self.endpoint is not None and not self.endpoint:
            raise ValueError("peer soniox endpoint override must be non-empty")
        if self.keepalive_interval_s is not None and self.keepalive_interval_s <= 0:
            raise ValueError("peer soniox keepalive override must be > 0")
        if self.trailing_silence_ms is not None and self.trailing_silence_ms < 0:
            raise ValueError("peer soniox trailing silence override must be >= 0")


@dataclass(slots=True)
class LLMSettings:
    concurrency_limit: int = 5

    def validate(self) -> None:
        if self.concurrency_limit <= 0:
            raise ValueError("concurrency_limit must be > 0")


@dataclass(slots=True)
class OSCSettings:
    host: str = "127.0.0.1"
    port: int = 9000
    chatbox_address: str = "/chatbox/input"
    chatbox_send: bool = True
    chatbox_clear: bool = False
    chatbox_max_chars: int = 144
    vrc_mic_intercept: bool = True
    chatbox_include_source: bool = True
    # Show your translation in the chatbox while you are still talking and
    # update it as more speech is recognized (final text replaces it).
    chatbox_live_preview: bool = True
    # control the app from the avatar menu (PuriPuly_* parameters, see
    # ui/avatar_controls.py); harmless when the avatar has none of them
    avatar_controls: bool = True

    def validate(self) -> None:
        if not self.host:
            raise ValueError("host must be non-empty")
        if not (0 < self.port <= 65535):
            raise ValueError("port must be in 1..65535")
        if not self.chatbox_address or not self.chatbox_address.startswith("/"):
            raise ValueError("chatbox_address must start with '/'")
        if self.chatbox_max_chars <= 0:
            raise ValueError("chatbox_max_chars must be > 0")


@dataclass(slots=True)
class ProviderSettings:
    stt: STTProviderName = STTProviderName.LOCAL_QWEN
    peer_stt: STTProviderName = STTProviderName.LOCAL_QWEN
    # Default to the free web translator so a fresh install works with no key and never
    # engages the (dead) managed OpenRouter flow. Must match TranslationSettings.model.
    llm: LLMProviderName = LLMProviderName.GOOGLE_TRANSLATE

    def validate(self) -> None:
        if not isinstance(self.stt, STTProviderName):
            raise ValueError("invalid stt provider")
        if not isinstance(self.peer_stt, STTProviderName):
            raise ValueError("invalid peer stt provider")
        if not isinstance(self.llm, LLMProviderName):
            raise ValueError("invalid llm provider")


@dataclass(slots=True)
class SecretsSettings:
    backend: SecretsBackend = SecretsBackend.KEYRING
    encrypted_file_path: str = "secrets.json"

    def validate(self) -> None:
        if not isinstance(self.backend, SecretsBackend):
            raise ValueError("invalid secrets backend")
        if self.backend == SecretsBackend.ENCRYPTED_FILE and not self.encrypted_file_path:
            raise ValueError("encrypted_file_path must be set for encrypted_file backend")


@dataclass(slots=True)
class GeminiSettings:
    llm_model: GeminiLLMModel = GeminiLLMModel.GEMINI_31_FLASH_LITE

    def validate(self) -> None:
        if not isinstance(self.llm_model, GeminiLLMModel):
            raise ValueError("invalid gemini llm model")


def normalize_qwen_workspace_endpoint(raw: str) -> str:
    """The workspace origin, from whatever the user pasted.

    The Model Studio console shows the endpoint WITH /compatible-mode/v1
    appended; docs sometimes show the bare origin; users add trailing slashes
    and whitespace. All of them normalize to the origin, so the rest of the
    code can append /api/v1 or /compatible-mode/v1 exactly as it does for the
    regional endpoints. Empty in, empty out.
    """
    value = (raw or "").strip().rstrip("/")
    for suffix in ("/compatible-mode/v1", "/api/v1"):
        if value.endswith(suffix):
            value = value[: -len(suffix)].rstrip("/")
    return value


@dataclass(slots=True)
class QwenSettings:
    region: QwenRegion = QwenRegion.BEIJING
    llm_model: QwenLLMModel = QwenLLMModel.QWEN_35_PLUS
    # r389: Alibaba workspace keys (sk-ws-…) only authenticate against their
    # own https://{WorkspaceId}.{region}.maas.aliyuncs.com endpoint — on the
    # shared regional endpoint they 401, which looks like a broken key.
    # Empty = classic key, regional endpoint.
    workspace_endpoint: str = ""

    def validate(self) -> None:
        if not isinstance(self.region, QwenRegion):
            raise ValueError("invalid qwen region")
        if not isinstance(self.llm_model, QwenLLMModel):
            raise ValueError("invalid qwen llm model")
        if not isinstance(self.workspace_endpoint, str):
            raise ValueError("invalid qwen workspace endpoint")
        normalized = normalize_qwen_workspace_endpoint(self.workspace_endpoint)
        if normalized and not normalized.startswith("https://"):
            raise ValueError("qwen workspace endpoint must start with https://")

    def get_llm_base_url(self) -> str:
        workspace = normalize_qwen_workspace_endpoint(self.workspace_endpoint)
        if workspace:
            # /api/v1 form on purpose: every consumer converts that suffix to
            # /compatible-mode/v1 the same way it does for regional URLs.
            return workspace + "/api/v1"
        if self.region == QwenRegion.BEIJING:
            return "https://dashscope.aliyuncs.com/api/v1"
        return "https://dashscope-intl.aliyuncs.com/api/v1"

    def get_asr_endpoint(self) -> str:
        if self.region == QwenRegion.BEIJING:
            return "wss://dashscope.aliyuncs.com/api-ws/v1/realtime"
        return "wss://dashscope-intl.aliyuncs.com/api-ws/v1/realtime"


@dataclass(slots=True)
class DeepSeekSettings:
    llm_model: DeepSeekLLMModel = DeepSeekLLMModel.DEEPSEEK_V4_FLASH

    def validate(self) -> None:
        if not isinstance(self.llm_model, DeepSeekLLMModel):
            raise ValueError("invalid deepseek llm model")


@dataclass(slots=True)
class CustomSTTSettings:
    base_url: str = "http://127.0.0.1:8000/v1"
    model: str = "whisper-1"

    def validate(self) -> None:
        if not isinstance(self.base_url, str) or not isinstance(self.model, str):
            raise ValueError("invalid custom speech server settings")


@dataclass(slots=True)
class OpenAISettings:
    llm_model: OpenAILLMModel = OpenAILLMModel.GPT_6_LUNA
    # optional weekly spending budget in USD for the usage ring; 0 = none.
    # Display only: translation keeps working past it.
    weekly_budget_usd: float = 0.0

    def validate(self) -> None:
        if not isinstance(self.llm_model, OpenAILLMModel):
            raise ValueError("invalid openai llm model")
        self.weekly_budget_usd = _parse_weekly_budget(self.weekly_budget_usd)


def _parse_weekly_budget(value: object) -> float:
    try:
        amount = float(str(value).strip().lstrip("$")) if value not in (None, "") else 0.0
    except (TypeError, ValueError):
        return 0.0
    if amount != amount or amount < 0:
        return 0.0
    return round(min(amount, 100_000.0), 2)


@dataclass(slots=True)
class LocalLLMSettings:
    backend: LocalLLMBackend = LocalLLMBackend.OLLAMA
    base_url: str = "http://127.0.0.1:11434/v1"
    model: str = "llama3.1:8b"
    extra_body: dict[str, object] = field(default_factory=_default_local_llm_extra_body)

    def validate(self) -> None:
        if not isinstance(self.backend, LocalLLMBackend):
            raise ValueError("invalid local llm backend")
        self.base_url = _normalize_local_llm_base_url(self.base_url)
        if not isinstance(self.base_url, str) or not self.base_url.strip():
            raise ValueError("invalid local llm base url")
        self.model = _normalize_local_llm_model(self.model)
        if not isinstance(self.model, str) or not self.model.strip():
            raise ValueError("invalid local llm model")
        if not isinstance(self.extra_body, dict):
            raise ValueError("invalid local llm extra body")
        normalized = {key: value for key, value in self.extra_body.items() if isinstance(key, str)}
        if len(normalized) != len(self.extra_body):
            raise ValueError("local llm extra body keys must be strings")
        lowered = {key.lower() for key in normalized}
        reserved = LOCAL_LLM_RESERVED_EXTRA_BODY_KEYS.intersection(lowered)
        if reserved:
            key = sorted(reserved)[0]
            raise ValueError(f"reserved local llm extra_body key: {key}")
        sensitive = LOCAL_LLM_SENSITIVE_EXTRA_BODY_KEYS.intersection(lowered)
        if sensitive:
            key = sorted(sensitive)[0]
            raise ValueError(f"sensitive local llm extra_body key: {key}")
        try:
            json.dumps(normalized, allow_nan=False)
        except (TypeError, ValueError) as exc:
            raise ValueError("local llm extra body must be JSON serializable") from exc
        self.extra_body = copy.deepcopy(normalized)


@dataclass(slots=True)
class OpenRouterSettings:
    llm_model: OpenRouterLLMModel = OpenRouterLLMModel.GEMMA_4_26B_A4B_IT
    routing_mode: OpenRouterRoutingMode = OpenRouterRoutingMode.LATENCY
    provider_routing: OpenRouterProviderRouting = OpenRouterProviderRouting.DEFAULT
    # NONE (not MANAGED): the managed trial is retired —
    # it must never be the default credential source.
    selected_source: OpenRouterCredentialSource = OpenRouterCredentialSource.NONE
    selection_alias: OpenRouterSelectionAlias | None = None
    fallback_selection_alias: OpenRouterFallbackSelectionAlias = (
        OpenRouterFallbackSelectionAlias.DEEPSEEK_V4_FLASH
    )
    broker_base_url: str = DEFAULT_OPENROUTER_BROKER_BASE_URL

    def __post_init__(self) -> None:
        (
            self.llm_model,
            self.selected_source,
            self.selection_alias,
        ) = _resolve_openrouter_runtime_main_selection(
            selection_alias=self.selection_alias,
            llm_model=self.llm_model,
            selected_source=self.selected_source,
        )

    def validate(self) -> None:
        if not isinstance(self.llm_model, OpenRouterLLMModel):
            raise ValueError("invalid openrouter llm model")
        if not isinstance(self.routing_mode, OpenRouterRoutingMode):
            raise ValueError("invalid openrouter routing mode")
        if not isinstance(self.provider_routing, OpenRouterProviderRouting):
            raise ValueError("invalid openrouter provider routing")
        if not isinstance(self.selected_source, OpenRouterCredentialSource):
            raise ValueError("invalid openrouter credential source")
        if self.selection_alias is not None and not isinstance(
            self.selection_alias, OpenRouterSelectionAlias
        ):
            raise ValueError("invalid openrouter selection alias")
        if self.selection_alias is None and self.selected_source != OpenRouterCredentialSource.NONE:
            raise ValueError("openrouter selection alias is required for active sources")
        if not isinstance(self.fallback_selection_alias, OpenRouterFallbackSelectionAlias):
            raise ValueError("invalid openrouter fallback selection alias")
        if not isinstance(self.broker_base_url, str):
            raise ValueError("invalid openrouter broker base url")


@dataclass(slots=True)
class UiSettings:
    locale: str = "en"
    overlay_enabled: bool = False
    peer_translation_enabled: bool = True
    peer_translation_eula_accepted: bool = False
    integrated_context_enabled: bool = True
    integrated_context_bootstrapped: bool = False
    show_pinyin: bool = True
    show_romaji: bool = True
    send_pinyin: bool = False
    send_romaji: bool = False
    show_latin: bool = True
    send_latin: bool = False
    # When True, pinyin is grouped into words (péngyǒu) via jieba segmentation; when
    # False it's per-syllable (péng yǒu). Applies to shown AND sent pinyin.
    pinyin_word_grouping: bool = True
    # Chatbox "reading only" format: send just the romanization (pinyin/romaji), no
    # original characters and no translation. The other combos are expressed by
    # chatbox_include_source (osc) × send_pinyin/romaji/latin; this adds the last one.
    chatbox_reading_only: bool = False
    # Register the app with SteamVR so it starts automatically alongside SteamVR
    # (and therefore VRChat VR sessions). Applied via the overlay exe's
    # --set-autolaunch one-shot; requires SteamVR running to (un)register.
    autolaunch_with_steamvr: bool = False
    # Download new builds in the background as soon as the launch check finds
    # one, so the sidebar button goes straight to "restart". Off = the button
    # asks before downloading.
    auto_download_updates: bool = True
    # r322: build number of the previous run — a change means "we just
    # updated"; the app announces the new build + top change once.
    last_run_build: int = 0
    # r331: show the what's-new dialog after an update (opt-out lives both in
    # the dialog itself and in Settings).
    show_update_notes_on_launch: bool = True
    # r649: show the boot splash while the app loads. Off closes it the instant
    # the app starts (it is drawn by the exe bootloader before Python runs, so
    # it can be dismissed immediately but not suppressed entirely).
    show_boot_splash: bool = True
    # r651: boot-splash opacity as a percentage (20..100). The build bakes 85%
    # into the splash so the bootloader shows it before Python; the app applies
    # this value on the next launch. Lower = less obtrusive while the app loads.
    boot_splash_opacity: int = 85
    self_in_overlay: bool = False
    typed_in_overlay: bool = False
    filter_peer_by_target_languages: bool = False
    # Unified translation view: hide the separate "Text Translation" card and
    # make typed messages mirror the Voice "Translate to" (reading) language.
    # Default on — most users want one target, not two independent directions.
    unified_translation_ui: bool = True
    # In-app chat log format — independent of the chatbox output format.
    chat_log_format: str = "orig_read_trans"
    # Per-language reading lines in the chat log (mirror of the overlay's r283
    # flags, independent values). Native default: own language's reading off.
    chat_show_pinyin: bool = True
    chat_show_romaji: bool = True
    chat_show_romaja: bool = True
    chat_show_latin: bool = True
    # Debug: mirror every outbound translation API request (prompt, context,
    # text, languages) into the program log so the user can inspect exactly
    # what is sent to which server. Off by default.
    log_api_request_content: bool = False
    # Push-to-talk Mute Sync: OSCQuery discovery of VRChat's live mic state.
    # OFF by default - starting the mDNS listener triggers a one-time Windows
    # firewall prompt, which toggle-mode users (the majority) never need.
    ptt_mute_sync: bool = False
    show_pending_echo: bool = True
    chatbox_send_peer: bool = False
    # When True, peer-voice loopback into your own chatbox sends only the final
    # translation (in your language) instead of the peer's original text too.
    chatbox_send_peer_translation_only: bool = False
    loopback_selected_languages_only: bool = False
    window_width: int = 0
    window_height: int = 0

    def validate(self) -> None:
        if not self.locale:
            raise ValueError("locale must be non-empty")


@dataclass(slots=True)
class DesktopFletOverlayBounds:
    x: int | float | None = None
    y: int | float | None = None
    width: int | float = DESKTOP_FLET_DEFAULT_WIDTH
    height: int | float = DESKTOP_FLET_DEFAULT_HEIGHT

    def validate(self) -> None:
        self.x, self.y = _normalize_desktop_flet_bounds_position(self.x, self.y)
        self.width = _normalize_desktop_flet_dimension(
            self.width,
            default=DESKTOP_FLET_DEFAULT_WIDTH,
            minimum=DESKTOP_FLET_MIN_WIDTH,
        )
        self.height = _normalize_desktop_flet_dimension(
            self.height,
            default=DESKTOP_FLET_DEFAULT_HEIGHT,
            minimum=DESKTOP_FLET_MIN_HEIGHT,
        )


@dataclass(slots=True)
class DesktopFletOverlayPosition:
    x: int | float | None = None
    y: int | float | None = None

    def validate(self) -> None:
        self.x, self.y = _normalize_desktop_flet_position(self.x, self.y)


# r362: glyph edge treatments, named as video players name them.
CAPTION_EDGE_STYLES = ("none", "shadow", "raised", "depressed", "outline")
DEFAULT_CAPTION_EDGE_STYLE = "shadow"


def _normalize_caption_edge_style(value: object) -> str:
    text = str(value or "").strip().lower()
    return text if text in CAPTION_EDGE_STYLES else DEFAULT_CAPTION_EDGE_STYLE


# r363: the box behind the GLYPHS, separate from the panel behind the whole
# caption area. Off by default so an update never changes how anyone's overlay
# already looks.
DEFAULT_TEXT_BACKGROUND_ALPHA = 0.0


@dataclass(slots=True, init=False)
class DesktopFletOverlayVisualSettings:
    background_alpha: float = DESKTOP_FLET_DEFAULT_BACKGROUND_ALPHA
    edge_style: str = DEFAULT_CAPTION_EDGE_STYLE
    text_background_alpha: float = DEFAULT_TEXT_BACKGROUND_ALPHA

    def __init__(
        self,
        text_scale: object = None,
        background_alpha: object = DESKTOP_FLET_DEFAULT_BACKGROUND_ALPHA,
        outline_width: object = None,
        edge_style: object = DEFAULT_CAPTION_EDGE_STYLE,
        text_background_alpha: object = DEFAULT_TEXT_BACKGROUND_ALPHA,
    ) -> None:
        _ = (text_scale, outline_width)
        self.background_alpha = background_alpha
        self.edge_style = edge_style
        self.text_background_alpha = text_background_alpha

    def validate(self) -> None:
        self.background_alpha = _normalize_desktop_flet_range(
            self.background_alpha,
            default=DESKTOP_FLET_DEFAULT_BACKGROUND_ALPHA,
            minimum=DESKTOP_FLET_MIN_BACKGROUND_ALPHA,
            maximum=DESKTOP_FLET_MAX_BACKGROUND_ALPHA,
        )
        self.edge_style = _normalize_caption_edge_style(self.edge_style)
        self.text_background_alpha = _normalize_desktop_flet_range(
            self.text_background_alpha,
            default=DEFAULT_TEXT_BACKGROUND_ALPHA,
            minimum=0.0,
            maximum=1.0,
        )

    @property
    def text_scale(self) -> float:
        return DESKTOP_FLET_DEFAULT_TEXT_SCALE

    @text_scale.setter
    def text_scale(self, _value: object) -> None:
        return

    @property
    def outline_width(self) -> None:
        return None

    @outline_width.setter
    def outline_width(self, _value: object) -> None:
        return


@dataclass(slots=True)
class DesktopFletOverlaySettings:
    size_preset: str = DESKTOP_FLET_DEFAULT_SIZE_PRESET
    position: DesktopFletOverlayPosition = field(default_factory=DesktopFletOverlayPosition)
    locked: bool = True
    visual: DesktopFletOverlayVisualSettings = field(
        default_factory=DesktopFletOverlayVisualSettings
    )

    def validate(self) -> None:
        self.size_preset = _parse_desktop_flet_size_preset(self.size_preset)
        if not isinstance(self.position, DesktopFletOverlayPosition):
            self.position = DesktopFletOverlayPosition()
        if not isinstance(self.locked, bool):
            self.locked = False
        if not isinstance(self.visual, DesktopFletOverlayVisualSettings):
            self.visual = DesktopFletOverlayVisualSettings()
        self.position.validate()
        self.visual.validate()

    @property
    def bounds(self) -> DesktopFletOverlayBounds:
        width, height = _desktop_flet_dimensions_for_preset(self.size_preset)
        return DesktopFletOverlayBounds(
            x=self.position.x,
            y=self.position.y,
            width=width,
            height=height,
        )

    @bounds.setter
    def bounds(self, value: object) -> None:
        bounds = _parse_desktop_flet_bounds(value)
        self.size_preset = _nearest_desktop_flet_size_preset(bounds.width, bounds.height)
        self.position = DesktopFletOverlayPosition(x=bounds.x, y=bounds.y)


@dataclass(slots=True)
class OverlaySettings:
    target: str = OVERLAY_TARGET_DESKTOP
    show_translation: bool = True
    show_peer_original: bool = True
    show_self: bool = True
    single_turn_mode: bool = True
    # Translate what the other person is saying while they are still talking
    # (cloud speech recognition) and show it on the overlay, marked "...";
    # the finished caption replaces it.
    peer_live_preview: bool = True
    # When True, the overlay auto-selects VR if SteamVR is running, otherwise the
    # desktop overlay — overridable by explicitly choosing a mode (sets this False).
    auto_switch: bool = True
    # Show romanization (pinyin/romaji/latin) in the overlay. Off keeps it out of the
    # overlay while the chat log still shows it.
    show_romanization: bool = True
    # Per-language reading lines, applied only while show_romanization is on. Lets a
    # Chinese reader keep Korean romaja while hiding pinyin they don't need (r283).
    show_pinyin: bool = True
    show_romaji: bool = True
    show_romaja: bool = True
    show_latin: bool = True
    # When True (default), show_peer_original is ignored and the overlay instead
    # mirrors osc.chatbox_include_source, so "send translation only" in General
    # applies consistently to both the VRChat chatbox and the overlay. Clicking the
    # "orig" toggle in the overlay's right-click menu sets this False, switching to
    # the explicit show_peer_original value as a one-off override.
    peer_original_follows_chatbox_format: bool = True
    calibration: OverlayCalibration = field(default_factory=OverlayCalibration)
    desktop_flet: DesktopFletOverlaySettings = field(default_factory=DesktopFletOverlaySettings)

    def validate(self) -> None:
        self.target = _parse_overlay_target(self.target)
        if not isinstance(self.show_translation, bool):
            raise ValueError("overlay show_translation must be a bool")
        if not isinstance(self.show_peer_original, bool):
            raise ValueError("overlay show_peer_original must be a bool")
        if not isinstance(self.show_self, bool):
            raise ValueError("overlay show_self must be a bool")
        if not isinstance(self.single_turn_mode, bool):
            raise ValueError("overlay single_turn_mode must be a bool")
        if not isinstance(self.auto_switch, bool):
            self.auto_switch = True
        if not isinstance(self.show_romanization, bool):
            self.show_romanization = True
        if not isinstance(self.show_pinyin, bool):
            self.show_pinyin = True
        if not isinstance(self.show_romaji, bool):
            self.show_romaji = True
        if not isinstance(self.show_romaja, bool):
            self.show_romaja = True
        if not isinstance(self.show_latin, bool):
            self.show_latin = True
        if not isinstance(self.peer_original_follows_chatbox_format, bool):
            self.peer_original_follows_chatbox_format = True
        self.calibration.validate()
        if not isinstance(self.desktop_flet, DesktopFletOverlaySettings):
            self.desktop_flet = DesktopFletOverlaySettings()
        self.desktop_flet.validate()


def effective_show_peer_original(settings: AppSettings) -> bool:
    """Resolve whether the overlay should show the peer's original (untranslated) text.

    Defaults to mirroring General's "send original alongside translation" chatbox
    setting, so the overlay and the VRChat chatbox agree without extra setup. The
    overlay's right-click "orig" toggle sets peer_original_follows_chatbox_format to
    False, switching to the explicit show_peer_original value as a one-off override.
    """
    if settings.overlay.peer_original_follows_chatbox_format:
        return settings.osc.chatbox_include_source
    return settings.overlay.show_peer_original


def effective_overlay_show_self(settings: AppSettings) -> bool:
    """Whether the presenter should admit ANY of the user's own content.

    r384: the presenter used overlay.show_self directly, which is the "show my
    own SPOKEN messages" setting, and applied it to the entire self channel --
    so typed messages were dropped whenever voice was off, however plainly the
    user had switched "show my own text" on. Measured live at ui.typed_in_overlay
    True, overlay.show_self False: nothing appeared and no toggle could fix it.

    The presenter cannot tell a typed utterance from a spoken one; the hub can,
    and already does (`_overlay_flag_for_utterance`). So this gate only answers
    the coarse question -- is any of it wanted at all -- and leaves the choice
    between the two to the one that has the information.
    """
    return bool(settings.ui.self_in_overlay) or bool(settings.ui.typed_in_overlay)


@dataclass(slots=True)
class ApiKeyVerificationSettings:
    """Stores API key verification status for each provider."""

    deepgram: bool = False
    soniox: bool = False
    google: bool = False
    openrouter: bool = False
    deepseek: bool = False
    openai: bool = False
    elevenlabs: bool = False
    alibaba_beijing: bool = False
    alibaba_singapore: bool = False
    deepl: bool = False

    def validate(self) -> None:
        pass  # No validation needed


@dataclass(slots=True)
class ManagedIdentitySettings:
    installation_id: str = ""
    release_token: str | None = None
    release_token_expires_at: str | None = None
    verified_hardware_hash: str | None = None
    verified_hardware_hash_salt_version: int | None = None
    active_managed_credential_ref: str | None = None
    active_managed_expires_at: str | None = None
    founder_letter_seen_credential_ref: str | None = None
    referral_id: str | None = None

    def validate(self) -> None:
        if not isinstance(self.installation_id, str):
            raise ValueError("managed installation_id must be a string")
        if self.release_token is not None and not isinstance(self.release_token, str):
            raise ValueError("managed release_token must be a string or None")
        if self.release_token_expires_at is not None and not isinstance(
            self.release_token_expires_at, str
        ):
            raise ValueError("managed release_token_expires_at must be a string or None")
        if self.verified_hardware_hash is not None and not isinstance(
            self.verified_hardware_hash, str
        ):
            raise ValueError("managed verified_hardware_hash must be a string or None")
        if isinstance(self.verified_hardware_hash_salt_version, bool) or (
            self.verified_hardware_hash_salt_version is not None
            and not isinstance(self.verified_hardware_hash_salt_version, int)
        ):
            raise ValueError("managed verified_hardware_hash_salt_version must be an int or None")
        if self.active_managed_credential_ref is not None and not isinstance(
            self.active_managed_credential_ref, str
        ):
            raise ValueError("managed active_managed_credential_ref must be a string or None")
        if self.active_managed_expires_at is not None and not isinstance(
            self.active_managed_expires_at, str
        ):
            raise ValueError("managed active_managed_expires_at must be a string or None")
        if self.founder_letter_seen_credential_ref is not None and not isinstance(
            self.founder_letter_seen_credential_ref, str
        ):
            raise ValueError("managed founder_letter_seen_credential_ref must be a string or None")
        self.referral_id = normalize_owned_referral_id(self.referral_id)


@dataclass(slots=True)
class AppSettings:
    settings_version: int = SETTINGS_SCHEMA_VERSION
    provider: ProviderSettings = field(default_factory=ProviderSettings)
    translation: TranslationSettings = field(default_factory=TranslationSettings)
    languages: LanguageSettings = field(default_factory=LanguageSettings)
    audio: AudioSettings = field(default_factory=AudioSettings)
    desktop_audio: DesktopAudioSettings = field(default_factory=DesktopAudioSettings)
    overlay: OverlaySettings = field(default_factory=OverlaySettings)
    stt: STTSettings = field(default_factory=STTSettings)
    deepgram_stt: DeepgramSTTSettings = field(default_factory=DeepgramSTTSettings)
    qwen_asr_stt: QwenASRSTTSettings = field(default_factory=QwenASRSTTSettings)
    soniox_stt: SonioxSTTSettings = field(default_factory=SonioxSTTSettings)
    whisper_stt: WhisperSTTSettings = field(default_factory=WhisperSTTSettings)
    peer_qwen_asr_stt: PeerQwenASRSTTSettings = field(default_factory=PeerQwenASRSTTSettings)
    peer_soniox_stt: PeerSonioxSTTSettings = field(default_factory=PeerSonioxSTTSettings)
    gemini: GeminiSettings = field(default_factory=GeminiSettings)
    openrouter: OpenRouterSettings = field(default_factory=OpenRouterSettings)
    qwen: QwenSettings = field(default_factory=QwenSettings)
    deepseek: DeepSeekSettings = field(default_factory=DeepSeekSettings)
    openai: OpenAISettings = field(default_factory=OpenAISettings)
    custom_stt: CustomSTTSettings = field(default_factory=CustomSTTSettings)
    local_llm: LocalLLMSettings = field(default_factory=LocalLLMSettings)
    llm: LLMSettings = field(default_factory=LLMSettings)
    osc: OSCSettings = field(default_factory=OSCSettings)
    secrets: SecretsSettings = field(default_factory=SecretsSettings)
    ui: UiSettings = field(default_factory=UiSettings)
    api_key_verified: ApiKeyVerificationSettings = field(default_factory=ApiKeyVerificationSettings)
    managed_identity: ManagedIdentitySettings = field(default_factory=ManagedIdentitySettings)
    system_prompt: str = ""
    system_prompts: dict[str, str] = field(default_factory=dict)

    @property
    def overlay_calibration(self) -> OverlayCalibration:
        return self.overlay.calibration

    @overlay_calibration.setter
    def overlay_calibration(self, value: OverlayCalibration) -> None:
        self.overlay.calibration = value

    def validate(self) -> None:
        if self.settings_version <= 0:
            raise ValueError("settings_version must be > 0")
        self.provider.validate()
        self.translation.validate()
        self.languages.validate()
        self.audio.validate()
        self.desktop_audio.validate()
        self.overlay.validate()
        self.stt.validate()
        self.deepgram_stt.validate()
        self.qwen_asr_stt.validate()
        self.soniox_stt.validate()
        self.peer_qwen_asr_stt.validate()
        self.peer_soniox_stt.validate()
        self.gemini.validate()
        self.openrouter.validate()
        self.qwen.validate()
        self.deepseek.validate()
        self.openai.validate()
        self.custom_stt.validate()
        self.local_llm.validate()
        self.llm.validate()
        self.osc.validate()
        self.secrets.validate()
        self.ui.validate()
        self.api_key_verified.validate()
        self.managed_identity.validate()
        for key, value in self.system_prompts.items():
            if not isinstance(key, str):
                raise ValueError("system_prompts keys must be strings")
            if not isinstance(value, str):
                raise ValueError("system_prompts values must be strings")


def _enum_to_value(obj: object) -> object:
    if isinstance(obj, Enum):
        return obj.value
    if isinstance(obj, dict):
        return {k: _enum_to_value(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_enum_to_value(v) for v in obj]
    return obj


# LISTEN speech models that send unfinished text while someone is talking -
# what the live caption preview translates. The others (the built-in local
# models, Deepgram, ...) only report finished lines.
PEER_LIVE_PREVIEW_PROVIDERS: frozenset[str] = frozenset({
    "gemini_transcribe",
    "soniox",
    "elevenlabs_scribe",
})


def peer_live_preview_supported(provider: object) -> bool:
    value = getattr(provider, "value", provider)
    return str(value or "") in PEER_LIVE_PREVIEW_PROVIDERS


def _parse_overlay_target(value: object) -> str:
    if isinstance(value, str):
        normalized = value.strip()
        if normalized in OVERLAY_TARGET_VALUES:
            return normalized
    return OVERLAY_TARGET_STEAMVR


def _finite_non_bool_number(value: object) -> int | float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        number = float(value)
    except OverflowError:
        return None
    if not math.isfinite(number):
        return None
    return value


def _clamp_float(value: float, *, minimum: float, maximum: float) -> float:
    return min(max(value, minimum), maximum)


def _normalize_desktop_flet_bounds_position(
    x_value: object,
    y_value: object,
) -> tuple[int | float | None, int | float | None]:
    return _normalize_desktop_flet_position(x_value, y_value)


def _normalize_desktop_flet_position(
    x_value: object,
    y_value: object,
) -> tuple[int | float | None, int | float | None]:
    x = _finite_non_bool_number(x_value)
    y = _finite_non_bool_number(y_value)
    if x is None or y is None:
        return None, None
    return x, y


def _normalize_desktop_flet_dimension(
    value: object,
    *,
    default: int,
    minimum: int,
) -> int | float:
    number = _finite_non_bool_number(value)
    if number is None:
        return default
    return max(number, minimum)


def _normalize_desktop_flet_range(
    value: object,
    *,
    default: float,
    minimum: float,
    maximum: float,
) -> float:
    number = _finite_non_bool_number(value)
    if number is None:
        return default
    return _clamp_float(number, minimum=minimum, maximum=maximum)


def _parse_desktop_flet_size_preset(value: object) -> str:
    if isinstance(value, str):
        normalized = value.strip()
        if normalized in DESKTOP_FLET_SIZE_PRESET_ORDER:
            return normalized
    return DESKTOP_FLET_DEFAULT_SIZE_PRESET


def _desktop_flet_dimensions_for_preset(preset: object) -> tuple[int, int]:
    return DESKTOP_FLET_SIZE_PRESETS[_parse_desktop_flet_size_preset(preset)]


def _valid_desktop_flet_legacy_dimension(value: object) -> int | float | None:
    number = _finite_non_bool_number(value)
    if number is None or number <= 0:
        return None
    return number


def _nearest_desktop_flet_size_preset(width_value: object, height_value: object) -> str:
    width = _valid_desktop_flet_legacy_dimension(width_value)
    height = _valid_desktop_flet_legacy_dimension(height_value)
    if width is None or height is None:
        return DESKTOP_FLET_DEFAULT_SIZE_PRESET

    scores: list[tuple[str, float]] = []
    for preset in DESKTOP_FLET_SIZE_PRESET_ORDER:
        preset_width, preset_height = DESKTOP_FLET_SIZE_PRESETS[preset]
        score = (
            abs(width - preset_width) / preset_width + abs(height - preset_height) / preset_height
        )
        scores.append((preset, score))

    lowest_score = min(score for _preset, score in scores)
    tied = [
        preset
        for preset, score in scores
        if math.isclose(score, lowest_score, rel_tol=0.0, abs_tol=1e-12)
    ]
    if DESKTOP_FLET_DEFAULT_SIZE_PRESET in tied:
        return DESKTOP_FLET_DEFAULT_SIZE_PRESET
    return tied[0]


def _normalize_desktop_flet_outline_width(value: object) -> float | None:
    if value is None:
        return None
    number = _finite_non_bool_number(value)
    if number is None or number <= 0:
        return None
    return _clamp_float(
        number,
        minimum=DESKTOP_FLET_MIN_OUTLINE_WIDTH,
        maximum=DESKTOP_FLET_MAX_OUTLINE_WIDTH,
    )


def _parse_desktop_flet_bounds(value: object) -> DesktopFletOverlayBounds:
    if isinstance(value, DesktopFletOverlayBounds):
        bounds = copy.deepcopy(value)
        bounds.validate()
        return bounds
    data = value if isinstance(value, dict) else {}
    x, y = _normalize_desktop_flet_bounds_position(data.get("x"), data.get("y"))
    return DesktopFletOverlayBounds(
        x=x,
        y=y,
        width=_normalize_desktop_flet_dimension(
            data.get("width"),
            default=DESKTOP_FLET_DEFAULT_WIDTH,
            minimum=DESKTOP_FLET_MIN_WIDTH,
        ),
        height=_normalize_desktop_flet_dimension(
            data.get("height"),
            default=DESKTOP_FLET_DEFAULT_HEIGHT,
            minimum=DESKTOP_FLET_MIN_HEIGHT,
        ),
    )


def _parse_desktop_flet_position(value: object) -> DesktopFletOverlayPosition:
    if isinstance(value, DesktopFletOverlayPosition):
        position = copy.deepcopy(value)
        position.validate()
        return position
    data: dict[str, object]
    if isinstance(value, DesktopFletOverlayBounds):
        data = {"x": value.x, "y": value.y}
    else:
        data = value if isinstance(value, dict) else {}
    x, y = _normalize_desktop_flet_position(data.get("x"), data.get("y"))
    return DesktopFletOverlayPosition(x=x, y=y)


def _parse_desktop_flet_visual(value: object) -> DesktopFletOverlayVisualSettings:
    if isinstance(value, DesktopFletOverlayVisualSettings):
        visual = copy.deepcopy(value)
        visual.validate()
        return visual
    data = value if isinstance(value, dict) else {}
    return DesktopFletOverlayVisualSettings(
        background_alpha=_normalize_desktop_flet_range(
            data.get("background_alpha"),
            default=DESKTOP_FLET_DEFAULT_BACKGROUND_ALPHA,
            minimum=DESKTOP_FLET_MIN_BACKGROUND_ALPHA,
            maximum=DESKTOP_FLET_MAX_BACKGROUND_ALPHA,
        ),
        edge_style=_normalize_caption_edge_style(data.get("edge_style")),
        text_background_alpha=_normalize_desktop_flet_range(
            data.get("text_background_alpha"),
            default=DEFAULT_TEXT_BACKGROUND_ALPHA,
            minimum=0.0,
            maximum=1.0,
        ),
    )


def _parse_desktop_flet_settings(value: object) -> DesktopFletOverlaySettings:
    if isinstance(value, DesktopFletOverlaySettings):
        settings = copy.deepcopy(value)
        settings.validate()
        return settings
    data = value if isinstance(value, dict) else {}
    bounds_data = data.get("bounds") if isinstance(data.get("bounds"), dict) else {}
    size_preset = (
        _parse_desktop_flet_size_preset(data.get("size_preset"))
        if "size_preset" in data
        else _nearest_desktop_flet_size_preset(
            bounds_data.get("width"),
            bounds_data.get("height"),
        )
    )
    position = (
        _parse_desktop_flet_position(data.get("position"))
        if "position" in data
        else _parse_desktop_flet_position(bounds_data)
    )
    return DesktopFletOverlaySettings(
        size_preset=size_preset,
        # Honor the stored lock state; absent means use the default (locked).
        locked=bool(data.get("locked", True)) if isinstance(data, dict) else True,
        position=position,
        visual=_parse_desktop_flet_visual(data.get("visual")),
    )


def _desktop_flet_bounds_to_dict(
    bounds: DesktopFletOverlayBounds,
) -> dict[str, int | float | None]:
    if not isinstance(bounds, DesktopFletOverlayBounds):
        bounds = DesktopFletOverlayBounds()
    bounds = copy.deepcopy(bounds)
    bounds.validate()
    return {
        "x": bounds.x,
        "y": bounds.y,
        "width": bounds.width,
        "height": bounds.height,
    }


def _desktop_flet_visual_to_dict(
    visual: DesktopFletOverlayVisualSettings,
) -> dict[str, float]:
    if not isinstance(visual, DesktopFletOverlayVisualSettings):
        visual = DesktopFletOverlayVisualSettings()
    visual = copy.deepcopy(visual)
    visual.validate()
    # r365b: the SAVE path enumerates fields too, so anything omitted here is
    # dropped on restart even after it starts working live.
    return {
        "background_alpha": visual.background_alpha,
        "edge_style": visual.edge_style,
        "text_background_alpha": visual.text_background_alpha,
    }


def _desktop_flet_settings_to_dict(settings: DesktopFletOverlaySettings) -> dict[str, object]:
    if not isinstance(settings, DesktopFletOverlaySettings):
        settings = DesktopFletOverlaySettings()
    settings = copy.deepcopy(settings)
    settings.validate()
    return {
        "size_preset": settings.size_preset,
        "position": {"x": settings.position.x, "y": settings.position.y},
        "visual": _desktop_flet_visual_to_dict(settings.visual),
    }


def to_dict(settings: AppSettings) -> dict[str, Any]:
    settings = copy.deepcopy(settings)
    if _translation_settings_is_exact_default(settings.translation):
        inferred_translation = _derive_translation_settings_from_runtime(
            settings,
            history=settings.translation.connection_history,
        )
        if not _translation_settings_is_exact_default(inferred_translation):
            settings.translation = inferred_translation
    materialize_translation_settings(settings)
    (
        normalized_openrouter_model,
        normalized_openrouter_selected_source,
        normalized_openrouter_selection_alias,
    ) = _resolve_openrouter_runtime_main_selection(
        selection_alias=settings.openrouter.selection_alias,
        llm_model=settings.openrouter.llm_model,
        selected_source=settings.openrouter.selected_source,
    )
    normalized_openrouter_selection_alias_value = (
        normalized_openrouter_selection_alias.value
        if normalized_openrouter_selection_alias is not None
        else None
    )

    data: dict[str, Any] = {
        "settings_version": settings.settings_version,
        "provider": {
            "stt": settings.provider.stt.value,
            "peer_stt": _parse_peer_stt_provider(settings.provider.peer_stt.value).value,
            "llm": settings.provider.llm.value,
        },
        "translation": _translation_settings_to_dict(settings.translation),
        "languages": {
            "source_language": settings.languages.source_language,
            "target_language": settings.languages.target_language,
            "peer_source_language": settings.languages.peer_source_language,
            "peer_target_language": settings.languages.peer_target_language,
            "auto_detect_peer_voice": settings.languages.auto_detect_peer_voice,
            "auto_detect_ignore_own": settings.languages.auto_detect_ignore_own,
            "ignore_fillers": settings.languages.ignore_fillers,
            "separate_target_language": settings.languages.separate_target_language,
            "recent_source_languages": settings.languages.recent_source_languages,
            "recent_target_languages": settings.languages.recent_target_languages,
            "active_preset": settings.languages.active_preset,
            "presets": [
                {
                    "source_language": p.source_language,
                    "target_languages": p.target_languages,
                    "peer_source_language": p.peer_source_language,
                    "peer_target_language": p.peer_target_language,
                    "extra_peer_sources": list(p.extra_peer_sources),
                    "extra_peer_targets": list(p.extra_peer_targets),
                    "stt_provider": p.stt_provider,
                    "peer_stt_provider": p.peer_stt_provider,
                }
                for p in settings.languages.presets
            ],
        },
        "audio": {
            "internal_sample_rate_hz": settings.audio.internal_sample_rate_hz,
            "internal_channels": settings.audio.internal_channels,
            "ring_buffer_ms": settings.audio.ring_buffer_ms,
            "input_host_api": settings.audio.input_host_api,
            "input_device": settings.audio.input_device,
        },
        "desktop_audio": {
            "output_device": settings.desktop_audio.output_device,
            "vad_speech_threshold": settings.desktop_audio.vad_speech_threshold,
            "vad_hangover_ms": settings.desktop_audio.vad_hangover_ms,
            "vad_pre_roll_ms": settings.desktop_audio.vad_pre_roll_ms,
            "auto_gain": settings.desktop_audio.auto_gain,
        },
        "overlay": {
            "target": _parse_overlay_target(settings.overlay.target),
            "show_translation": settings.overlay.show_translation,
            "show_peer_original": settings.overlay.show_peer_original,
            "show_self": settings.overlay.show_self,
            "single_turn_mode": settings.overlay.single_turn_mode,
            "peer_live_preview": settings.overlay.peer_live_preview,
            "show_romanization": settings.overlay.show_romanization,
            "show_pinyin": settings.overlay.show_pinyin,
            "show_romaji": settings.overlay.show_romaji,
            "show_romaja": settings.overlay.show_romaja,
            "show_latin": settings.overlay.show_latin,
            "peer_original_follows_chatbox_format": (
                settings.overlay.peer_original_follows_chatbox_format
            ),
            "calibration": settings.overlay.calibration.to_dict(),
            "desktop_flet": _desktop_flet_settings_to_dict(settings.overlay.desktop_flet),
        },
        "stt": {
            "drain_timeout_s": settings.stt.drain_timeout_s,
            "vad_speech_threshold": settings.stt.vad_speech_threshold,
            "low_latency_mode": settings.stt.low_latency_mode,
            "low_latency_vad_hangover_ms": settings.stt.low_latency_vad_hangover_ms,
            "low_latency_merge_gap_ms": settings.stt.low_latency_merge_gap_ms,
            "low_latency_spec_retry_max": settings.stt.low_latency_spec_retry_max,
            "custom_vocabulary_enabled": settings.stt.custom_vocabulary_enabled,
            "custom_terms": _parse_custom_terms(settings.stt.custom_terms),
            "mic_denoise": settings.stt.mic_denoise,
            "mic_auto_gain": settings.stt.mic_auto_gain,
            "speaker_id": settings.stt.speaker_id,
        },
        "deepgram_stt": {
            "model": settings.deepgram_stt.model,
        },
        "qwen_asr_stt": {
            "model": settings.qwen_asr_stt.model,
            "endpoint": settings.qwen.get_asr_endpoint(),
        },
        "soniox_stt": {
            "model": settings.soniox_stt.model,
            "endpoint": settings.soniox_stt.endpoint,
            "keepalive_interval_s": settings.soniox_stt.keepalive_interval_s,
            "trailing_silence_ms": settings.soniox_stt.trailing_silence_ms,
        },
        "gemini": {
            "llm_model": settings.gemini.llm_model.value,
        },
        "openrouter": {
            "llm_model": normalized_openrouter_model.value,
            "routing_mode": settings.openrouter.routing_mode.value,
            "provider_routing": settings.openrouter.provider_routing.value,
            "selected_source": normalized_openrouter_selected_source.value,
            "selection_alias": normalized_openrouter_selection_alias_value,
            "fallback_selection_alias": settings.openrouter.fallback_selection_alias.value,
            "broker_base_url": settings.openrouter.broker_base_url,
        },
        "qwen": {
            "region": settings.qwen.region.value,
            "llm_model": settings.qwen.llm_model.value,
            "workspace_endpoint": settings.qwen.workspace_endpoint,
        },
        "deepseek": {
            "llm_model": settings.deepseek.llm_model.value,
        },
        "openai": {
            "llm_model": settings.openai.llm_model.value,
            "weekly_budget_usd": settings.openai.weekly_budget_usd,
        },
        "custom_stt": {
            "base_url": settings.custom_stt.base_url,
            "model": settings.custom_stt.model,
        },
        "local_llm": {
            "backend": settings.local_llm.backend.value,
            "base_url": _parse_local_llm_base_url(settings.local_llm.base_url),
            "model": _parse_local_llm_model(settings.local_llm.model),
            "extra_body": _parse_local_llm_extra_body(settings.local_llm.extra_body),
        },
        "llm": {"concurrency_limit": settings.llm.concurrency_limit},
        "osc": {
            "host": settings.osc.host,
            "port": settings.osc.port,
            "chatbox_address": settings.osc.chatbox_address,
            "chatbox_send": settings.osc.chatbox_send,
            "chatbox_clear": settings.osc.chatbox_clear,
            "chatbox_max_chars": settings.osc.chatbox_max_chars,
            "vrc_mic_intercept": settings.osc.vrc_mic_intercept,
            "chatbox_include_source": settings.osc.chatbox_include_source,
            "chatbox_live_preview": settings.osc.chatbox_live_preview,
            "avatar_controls": settings.osc.avatar_controls,
        },
        "secrets": {
            "backend": settings.secrets.backend.value,
            "encrypted_file_path": settings.secrets.encrypted_file_path,
        },
        "ui": {
            "locale": settings.ui.locale,
            "peer_translation_eula_accepted": settings.ui.peer_translation_eula_accepted,
            "integrated_context_enabled": settings.ui.integrated_context_enabled,
            "integrated_context_bootstrapped": settings.ui.integrated_context_bootstrapped,
            "show_pinyin": settings.ui.show_pinyin,
            "show_romaji": settings.ui.show_romaji,
            "send_pinyin": settings.ui.send_pinyin,
            "send_romaji": settings.ui.send_romaji,
            "show_latin": settings.ui.show_latin,
            "send_latin": settings.ui.send_latin,
            "pinyin_word_grouping": settings.ui.pinyin_word_grouping,
            "chatbox_reading_only": settings.ui.chatbox_reading_only,
            "autolaunch_with_steamvr": settings.ui.autolaunch_with_steamvr,
            "auto_download_updates": settings.ui.auto_download_updates,
            "last_run_build": settings.ui.last_run_build,
            "show_update_notes_on_launch": settings.ui.show_update_notes_on_launch,
            "show_boot_splash": settings.ui.show_boot_splash,
            "boot_splash_opacity": settings.ui.boot_splash_opacity,
            "self_in_overlay": settings.ui.self_in_overlay,
            "typed_in_overlay": settings.ui.typed_in_overlay,
            # Persisted so the overlay/peer toggles are restored on next launch.
            "overlay_enabled": settings.ui.overlay_enabled,
            "peer_translation_enabled": settings.ui.peer_translation_enabled,
            "filter_peer_by_target_languages": settings.ui.filter_peer_by_target_languages,
            "unified_translation_ui": settings.ui.unified_translation_ui,
        "chat_log_format": settings.ui.chat_log_format,
        "chat_show_pinyin": settings.ui.chat_show_pinyin,
        "chat_show_romaji": settings.ui.chat_show_romaji,
        "chat_show_romaja": settings.ui.chat_show_romaja,
        "chat_show_latin": settings.ui.chat_show_latin,
            "log_api_request_content": settings.ui.log_api_request_content,
            "ptt_mute_sync": settings.ui.ptt_mute_sync,
            "show_pending_echo": settings.ui.show_pending_echo,
            "chatbox_send_peer": settings.ui.chatbox_send_peer,
            "chatbox_send_peer_translation_only": settings.ui.chatbox_send_peer_translation_only,
            "loopback_selected_languages_only": settings.ui.loopback_selected_languages_only,
            "window_width": settings.ui.window_width,
            "window_height": settings.ui.window_height,
        },
        "api_key_verified": {
            "deepgram": settings.api_key_verified.deepgram,
            "soniox": settings.api_key_verified.soniox,
            "google": settings.api_key_verified.google,
            "openrouter": settings.api_key_verified.openrouter,
            "deepseek": settings.api_key_verified.deepseek,
            "openai": settings.api_key_verified.openai,
            "elevenlabs": settings.api_key_verified.elevenlabs,
            "alibaba_beijing": settings.api_key_verified.alibaba_beijing,
            "alibaba_singapore": settings.api_key_verified.alibaba_singapore,
            "deepl": settings.api_key_verified.deepl,
        },
        "managed_identity": {
            "installation_id": settings.managed_identity.installation_id,
            "release_token": settings.managed_identity.release_token,
            "release_token_expires_at": settings.managed_identity.release_token_expires_at,
            "verified_hardware_hash": settings.managed_identity.verified_hardware_hash,
            "verified_hardware_hash_salt_version": (
                settings.managed_identity.verified_hardware_hash_salt_version
            ),
            "active_managed_credential_ref": (
                settings.managed_identity.active_managed_credential_ref
            ),
            "active_managed_expires_at": settings.managed_identity.active_managed_expires_at,
            "founder_letter_seen_credential_ref": (
                settings.managed_identity.founder_letter_seen_credential_ref
            ),
            "referral_id": normalize_owned_referral_id(settings.managed_identity.referral_id),
        },
        "system_prompt": settings.system_prompt,
    }
    return _enum_to_value(data)  # type: ignore[return-value]


def _parse_stt_provider(value: str) -> STTProviderName:
    """Parse STT provider, mapping legacy values to supported providers."""
    if value == "alibaba":
        return STTProviderName.QWEN_ASR
    try:
        return STTProviderName(value)
    except ValueError:
        return STTProviderName.DEEPGRAM


def _parse_peer_stt_provider(value: str) -> STTProviderName:
    return _parse_stt_provider(value)


def _parse_llm_provider(value: object) -> LLMProviderName:
    if isinstance(value, str):
        normalized = value.strip()
        try:
            return LLMProviderName(normalized)
        except ValueError:
            pass
    return LLMProviderName.GEMINI


def _parse_qwen_llm_model(value: object) -> QwenLLMModel:
    if isinstance(value, str):
        normalized = value.strip()
        if normalized == "qwen-mt-flash":
            normalized = QwenLLMModel.QWEN_35_PLUS.value
        try:
            return QwenLLMModel(normalized)
        except ValueError:
            pass
    return QwenLLMModel.QWEN_35_PLUS


def _parse_gemini_llm_model(value: object) -> GeminiLLMModel:
    if isinstance(value, str):
        normalized = value.strip()
        if normalized in {"gemini-3-flash", "gemini-3-flash-preview", "gemini-3.7-flash"}:
            normalized = GeminiLLMModel.GEMINI_3_FLASH.value
        elif normalized in {"gemini-3.1-flash-lite", "gemini-3.1-flash-lite-preview"}:
            normalized = GeminiLLMModel.GEMINI_31_FLASH_LITE.value
        try:
            return GeminiLLMModel(normalized)
        except ValueError:
            pass
    return GeminiLLMModel.GEMINI_31_FLASH_LITE


def _parse_deepseek_llm_model(value: object) -> DeepSeekLLMModel:
    if isinstance(value, str):
        normalized = value.strip()
        if normalized in {"deepseek-chat", "deepseek-v4-flash"}:
            normalized = DeepSeekLLMModel.DEEPSEEK_V4_FLASH.value
        try:
            return DeepSeekLLMModel(normalized)
        except ValueError:
            pass
    return DeepSeekLLMModel.DEEPSEEK_V4_FLASH


def _parse_openai_llm_model(value: object) -> OpenAILLMModel:
    if isinstance(value, str):
        try:
            return OpenAILLMModel(value.strip())
        except ValueError:
            pass
    return OpenAILLMModel.GPT_6_LUNA


def _parse_openrouter_llm_model(value: object) -> OpenRouterLLMModel:
    if isinstance(value, str):
        normalized = value.strip()
        if normalized == LEGACY_OPENROUTER_MODEL_DEEPSEEK_V4_FLASH:
            normalized = OPENROUTER_MODEL_DEEPSEEK_V4_FLASH
        try:
            return OpenRouterLLMModel(normalized)
        except ValueError:
            pass
    return OpenRouterLLMModel.GEMMA_4_26B_A4B_IT


def _parse_openrouter_routing_mode(value: object) -> OpenRouterRoutingMode:
    if isinstance(value, str):
        normalized = value.strip()
        try:
            return OpenRouterRoutingMode(normalized)
        except ValueError:
            pass
    return OpenRouterRoutingMode.LATENCY


def _parse_openrouter_provider_routing(value: object) -> OpenRouterProviderRouting:
    if isinstance(value, str):
        normalized = value.strip()
        try:
            return OpenRouterProviderRouting(normalized)
        except ValueError:
            pass
    return OpenRouterProviderRouting.DEFAULT


def _parse_openrouter_credential_source(
    value: object,
    *,
    fallback: OpenRouterCredentialSource = OpenRouterCredentialSource.NONE,
) -> OpenRouterCredentialSource:
    if isinstance(value, str):
        normalized = value.strip()
        try:
            return OpenRouterCredentialSource(normalized)
        except ValueError:
            pass
    return fallback


def _parse_openrouter_selection_alias_profile(value: object):
    if isinstance(value, str):
        normalized = value.strip()
        if normalized:
            return get_openrouter_llm_profile(normalized)
    return None


def _derive_openrouter_selection_alias(
    llm_model: OpenRouterLLMModel,
    selected_source: OpenRouterCredentialSource,
) -> OpenRouterSelectionAlias:
    alias = get_openrouter_selection_alias_for_model_and_source(
        llm_model.value,
        selected_source.value,
    )
    if alias is None:
        alias = (
            OpenRouterSelectionAlias.GEMMA4_MANAGED.value
            if selected_source == OpenRouterCredentialSource.MANAGED
            else OpenRouterSelectionAlias.GEMMA4_BYOK.value
        )
    return OpenRouterSelectionAlias(alias)


def _parse_openrouter_selection_alias(
    value: object,
    *,
    llm_model: OpenRouterLLMModel,
    selected_source: OpenRouterCredentialSource,
) -> OpenRouterSelectionAlias:
    profile = _parse_openrouter_selection_alias_profile(value)
    if profile is not None and profile.openrouter_model is not None:
        canonical_alias = openrouter_alias_for_fields(
            model=profile.openrouter_model,
            source=profile.openrouter_source,
        )
        if canonical_alias is not None:
            return OpenRouterSelectionAlias(canonical_alias)
    return _derive_openrouter_selection_alias(llm_model, selected_source)


def _parse_openrouter_fallback_selection_alias(value: object) -> OpenRouterFallbackSelectionAlias:
    if isinstance(value, str):
        normalized = normalize_openrouter_fallback_selection_alias(value)
        if normalized is not None:
            try:
                return OpenRouterFallbackSelectionAlias(normalized)
            except ValueError:
                pass
    return OpenRouterFallbackSelectionAlias.DEEPSEEK_V4_FLASH


def _resolve_openrouter_runtime_main_selection(
    *,
    selection_alias: object,
    llm_model: object,
    selected_source: object,
) -> tuple[
    OpenRouterLLMModel,
    OpenRouterCredentialSource,
    OpenRouterSelectionAlias | None,
]:
    selection_profile = _parse_openrouter_selection_alias_profile(selection_alias)
    if selection_profile is not None and selection_profile.openrouter_model is not None:
        resolved_llm_model = _parse_openrouter_llm_model(selection_profile.openrouter_model)
        resolved_selected_source = _parse_openrouter_credential_source(
            selection_profile.openrouter_source
        )
        if (
            resolved_selected_source == OpenRouterCredentialSource.NONE
            and _parse_openrouter_credential_source(selected_source)
            != OpenRouterCredentialSource.NONE
        ):
            resolved_selected_source = _parse_openrouter_credential_source(selected_source)
        if resolved_selected_source == OpenRouterCredentialSource.NONE:
            return resolved_llm_model, resolved_selected_source, None
        canonical_selection_alias = _derive_openrouter_selection_alias(
            resolved_llm_model,
            resolved_selected_source,
        )
        canonical_profile = get_openrouter_llm_profile(canonical_selection_alias.value)
        assert canonical_profile is not None and canonical_profile.openrouter_model is not None
        return (
            _parse_openrouter_llm_model(canonical_profile.openrouter_model),
            _parse_openrouter_credential_source(canonical_profile.openrouter_source),
            canonical_selection_alias,
        )

    normalized_llm_model = _parse_openrouter_llm_model(llm_model)
    normalized_selected_source = _parse_openrouter_credential_source(selected_source)
    if normalized_selected_source == OpenRouterCredentialSource.NONE:
        return normalized_llm_model, normalized_selected_source, None
    normalized_selection_alias = _derive_openrouter_selection_alias(
        normalized_llm_model, normalized_selected_source
    )
    normalized_profile = get_openrouter_llm_profile(normalized_selection_alias.value)
    assert normalized_profile is not None and normalized_profile.openrouter_model is not None
    return (
        _parse_openrouter_llm_model(normalized_profile.openrouter_model),
        _parse_openrouter_credential_source(normalized_profile.openrouter_source),
        normalized_selection_alias,
    )


def _parse_openrouter_broker_base_url(value: object) -> str:
    _ = value
    return DEFAULT_OPENROUTER_BROKER_BASE_URL


def _parse_local_llm_backend(value: object) -> LocalLLMBackend:
    if isinstance(value, str):
        try:
            return LocalLLMBackend(value.strip())
        except ValueError:
            pass
    return LocalLLMBackend.OLLAMA


def _normalize_local_llm_base_url(value: str) -> str:
    if not isinstance(value, str):
        raise ValueError("invalid local llm base url")
    try:
        parsed = urlsplit(value.strip())
        _ = parsed.port
    except ValueError as exc:
        raise ValueError("invalid local llm base url") from exc
    if parsed.scheme not in {"http", "https"}:
        raise ValueError("invalid local llm base url")
    if not parsed.hostname:
        raise ValueError("invalid local llm base url")
    if (
        "@" in parsed.netloc
        or parsed.username
        or parsed.password
        or parsed.query
        or parsed.fragment
    ):
        raise ValueError("invalid local llm base url")
    return urlunsplit((parsed.scheme, parsed.netloc, parsed.path.rstrip("/"), "", ""))


def _parse_local_llm_base_url(value: object) -> str:
    if isinstance(value, str):
        try:
            return _normalize_local_llm_base_url(value)
        except ValueError:
            pass
    return "http://127.0.0.1:11434/v1"


def _normalize_local_llm_model(value: str) -> str:
    if not isinstance(value, str):
        raise ValueError("invalid local llm model")
    normalized = value.strip()
    if not normalized:
        raise ValueError("invalid local llm model")
    return normalized


def _parse_local_llm_model(value: object) -> str:
    if isinstance(value, str):
        try:
            return _normalize_local_llm_model(value)
        except ValueError:
            pass
    return "llama3.1:8b"


def _parse_local_llm_extra_body(value: object) -> dict[str, object]:
    if not isinstance(value, dict):
        return _default_local_llm_extra_body()
    normalized = {key: val for key, val in value.items() if isinstance(key, str)}
    lowered = {key.lower() for key in normalized}
    if LOCAL_LLM_RESERVED_EXTRA_BODY_KEYS.intersection(lowered):
        return _default_local_llm_extra_body()
    if LOCAL_LLM_SENSITIVE_EXTRA_BODY_KEYS.intersection(lowered):
        return _default_local_llm_extra_body()
    try:
        json.dumps(normalized, allow_nan=False)
    except (TypeError, ValueError):
        return _default_local_llm_extra_body()
    return copy.deepcopy(normalized)


def _normalize_local_llm_data(data: dict[str, Any]) -> bool:
    raw_local_llm = data.get("local_llm")
    local_llm_data = raw_local_llm if isinstance(raw_local_llm, dict) else {}
    normalized = {
        "backend": _parse_local_llm_backend(local_llm_data.get("backend")).value,
        "base_url": _parse_local_llm_base_url(local_llm_data.get("base_url")),
        "model": _parse_local_llm_model(local_llm_data.get("model")),
        "extra_body": _parse_local_llm_extra_body(local_llm_data.get("extra_body")),
    }
    if raw_local_llm != normalized:
        data["local_llm"] = normalized
        return True
    return False


def _loaded_llm_provider(settings_data: dict[str, Any]) -> LLMProviderName:
    provider_data = settings_data.get("provider")
    provider_llm_value = (
        provider_data.get("llm", LLMProviderName.GEMINI.value)
        if isinstance(provider_data, dict)
        else LLMProviderName.GEMINI.value
    )
    return _parse_llm_provider(provider_llm_value)


def _default_openrouter_credential_source_value(data: dict[str, Any]) -> OpenRouterCredentialSource:
    if _loaded_llm_provider(data) == LLMProviderName.OPENROUTER:
        return OpenRouterCredentialSource.BYOK
    return OpenRouterCredentialSource.NONE


def _get_raw_openrouter_selected_source(openrouter_data: dict[str, Any]) -> object:
    if "selected_source" in openrouter_data:
        return openrouter_data["selected_source"]
    if "credential_source" in openrouter_data:
        return openrouter_data["credential_source"]
    if "selected_credential_source" in openrouter_data:
        return openrouter_data["selected_credential_source"]
    return None


def _resolve_openrouter_main_selection(
    openrouter_data: dict[str, Any],
    settings_data: dict[str, Any],
) -> tuple[
    OpenRouterLLMModel,
    OpenRouterCredentialSource,
    OpenRouterSelectionAlias | None,
]:
    raw_selected_source = _parse_openrouter_credential_source(
        _get_raw_openrouter_selected_source(openrouter_data),
        fallback=_default_openrouter_credential_source_value(settings_data),
    )
    if (
        _loaded_llm_provider(settings_data) == LLMProviderName.OPENROUTER
        and raw_selected_source == OpenRouterCredentialSource.NONE
    ):
        raw_selected_source = _default_openrouter_credential_source_value(settings_data)
    selection_profile = _parse_openrouter_selection_alias_profile(
        openrouter_data.get("selection_alias")
    )
    if raw_selected_source == OpenRouterCredentialSource.NONE:
        llm_default = (
            selection_profile.openrouter_model
            if selection_profile is not None and selection_profile.openrouter_model is not None
            else OpenRouterLLMModel.GEMMA_4_26B_A4B_IT.value
        )
        llm_model = _parse_openrouter_llm_model(openrouter_data.get("llm_model", llm_default))
        return llm_model, raw_selected_source, None

    if selection_profile is not None and selection_profile.openrouter_model is not None:
        llm_model = _parse_openrouter_llm_model(selection_profile.openrouter_model)
        selected_source = _parse_openrouter_credential_source(
            selection_profile.openrouter_source,
            fallback=_default_openrouter_credential_source_value(settings_data),
        )
        if (
            selected_source == OpenRouterCredentialSource.NONE
            and raw_selected_source != OpenRouterCredentialSource.NONE
        ):
            selected_source = raw_selected_source
        if selected_source == OpenRouterCredentialSource.NONE:
            return llm_model, selected_source, None
        selection_alias = _derive_openrouter_selection_alias(llm_model, selected_source)
        return llm_model, selected_source, selection_alias

    llm_model = _parse_openrouter_llm_model(openrouter_data.get("llm_model"))
    selected_source = raw_selected_source
    selection_alias = _derive_openrouter_selection_alias(llm_model, selected_source)
    return llm_model, selected_source, selection_alias


def _derive_translation_settings_from_runtime_values(
    *,
    provider_llm: LLMProviderName,
    openrouter_model: OpenRouterLLMModel,
    openrouter_selected_source: OpenRouterCredentialSource,
    openrouter_provider_routing: OpenRouterProviderRouting,
    gemini_model: GeminiLLMModel,
    qwen_model: QwenLLMModel,
    deepseek_model: DeepSeekLLMModel,
    openai_model: OpenAILLMModel = OpenAILLMModel.GPT_6_LUNA,
    history: object = None,
) -> TranslationSettings:
    normalized_history = _parse_translation_connection_history(history)

    if provider_llm == LLMProviderName.OPENROUTER:
        if openrouter_model == OpenRouterLLMModel.GEMMA_4_26B_A4B_IT:
            return _normalize_translation_settings(
                model=TranslationModel.GEMMA4,
                connection=_translation_connection_from_openrouter_source(
                    openrouter_selected_source,
                    model=TranslationModel.GEMMA4,
                    provider_routing=openrouter_provider_routing,
                ),
                history=normalized_history,
            )
        if openrouter_model == OpenRouterLLMModel.DEEPSEEK_V4_FLASH:
            return _normalize_translation_settings(
                model=TranslationModel.DEEPSEEK_V4_FLASH,
                connection=_translation_connection_from_openrouter_source(
                    openrouter_selected_source,
                    model=TranslationModel.DEEPSEEK_V4_FLASH,
                    provider_routing=openrouter_provider_routing,
                ),
                history=normalized_history,
            )
        if openrouter_model == OpenRouterLLMModel.QWEN_35_FLASH_02_23:
            return _normalize_translation_settings(
                model=TranslationModel.DEEPSEEK_V4_FLASH,
                connection=_history_connection_or_default(
                    TranslationModel.DEEPSEEK_V4_FLASH,
                    normalized_history,
                ),
                history=normalized_history,
            )

    if provider_llm == LLMProviderName.LOCAL_LLM:
        return _normalize_translation_settings(
            model=TranslationModel.LOCAL_LLM,
            connection=TranslationConnection.OLLAMA,
            history=normalized_history,
        )

    if provider_llm == LLMProviderName.INDEX_TRANSLATE:
        return _normalize_translation_settings(
            model=TranslationModel.INDEX_TRANSLATE,
            connection=TranslationConnection.FREE_WEB,
            history=normalized_history,
        )

    if provider_llm == LLMProviderName.DEEPSEEK:
        if deepseek_model == DeepSeekLLMModel.DEEPSEEK_V4_PRO:
            return _normalize_translation_settings(
                model=TranslationModel.DEEPSEEK_V4_PRO,
                connection=TranslationConnection.OFFICIAL_BYOK,
                history=normalized_history,
            )
        return _normalize_translation_settings(
            model=TranslationModel.DEEPSEEK_V4_FLASH,
            connection=TranslationConnection.OFFICIAL_BYOK,
            history=normalized_history,
        )

    if provider_llm == LLMProviderName.OPENAI:
        return _normalize_translation_settings(
            model=(
                TranslationModel.GPT_61_SOL
                if openai_model == OpenAILLMModel.GPT_61_SOL
                else TranslationModel.GPT_6_LUNA
            ),
            connection=TranslationConnection.OFFICIAL_BYOK,
            history=normalized_history,
        )

    if provider_llm == LLMProviderName.QWEN:
        if qwen_model == QwenLLMModel.QWEN_35_FLASH:
            return _normalize_translation_settings(
                model=TranslationModel.DEEPSEEK_V4_FLASH,
                connection=_history_connection_or_default(
                    TranslationModel.DEEPSEEK_V4_FLASH,
                    normalized_history,
                ),
                history=normalized_history,
            )
        return _normalize_translation_settings(
            model=TranslationModel.QWEN_35_PLUS,
            connection=TranslationConnection.OFFICIAL_BYOK,
            history=normalized_history,
        )

    if gemini_model == GeminiLLMModel.GEMINI_3_FLASH:
        return _normalize_translation_settings(
            model=TranslationModel.GEMINI_3_FLASH,
            connection=TranslationConnection.OFFICIAL_BYOK,
            history=normalized_history,
        )
    return _normalize_translation_settings(
        model=TranslationModel.GEMINI_31_FLASH_LITE,
        connection=TranslationConnection.OFFICIAL_BYOK,
        history=normalized_history,
    )


def _derive_translation_settings_from_runtime(
    settings: AppSettings,
    history: object = None,
) -> TranslationSettings:
    return _derive_translation_settings_from_runtime_values(
        provider_llm=settings.provider.llm,
        openrouter_model=settings.openrouter.llm_model,
        openrouter_selected_source=settings.openrouter.selected_source,
        openrouter_provider_routing=settings.openrouter.provider_routing,
        gemini_model=settings.gemini.llm_model,
        qwen_model=settings.qwen.llm_model,
        deepseek_model=settings.deepseek.llm_model,
        openai_model=settings.openai.llm_model,
        history=history,
    )


def materialize_translation_settings(settings: AppSettings) -> AppSettings:
    settings.translation = _normalize_translation_settings(
        model=_parse_translation_model(settings.translation.model),
        connection=_parse_translation_connection(settings.translation.connection),
        history=settings.translation.connection_history,
    )
    model = settings.translation.model
    connection = settings.translation.connection

    if model == TranslationModel.GEMMA4:
        settings.provider.llm = LLMProviderName.OPENROUTER
        settings.openrouter.llm_model = OpenRouterLLMModel.GEMMA_4_26B_A4B_IT
        settings.openrouter.provider_routing = OpenRouterProviderRouting.DEFAULT
        settings.openrouter.selected_source = (
            OpenRouterCredentialSource.MANAGED
            if connection == TranslationConnection.MANAGED
            else OpenRouterCredentialSource.BYOK
        )
        settings.openrouter.selection_alias = _derive_openrouter_selection_alias(
            settings.openrouter.llm_model,
            settings.openrouter.selected_source,
        )
        return settings

    if model == TranslationModel.DEEPSEEK_V4_FLASH:
        if connection == TranslationConnection.OFFICIAL_BYOK:
            settings.provider.llm = LLMProviderName.DEEPSEEK
            settings.openrouter.provider_routing = OpenRouterProviderRouting.DEFAULT
            settings.deepseek.llm_model = DeepSeekLLMModel.DEEPSEEK_V4_FLASH
            return settings
        settings.provider.llm = LLMProviderName.OPENROUTER
        settings.openrouter.llm_model = OpenRouterLLMModel.DEEPSEEK_V4_FLASH
        settings.openrouter.provider_routing = (
            OpenRouterProviderRouting.DEEPSEEK_ONLY
            if connection == TranslationConnection.MANAGED_CHINA
            else OpenRouterProviderRouting.DEFAULT
        )
        settings.openrouter.selected_source = (
            OpenRouterCredentialSource.MANAGED
            if connection in (TranslationConnection.MANAGED, TranslationConnection.MANAGED_CHINA)
            else OpenRouterCredentialSource.BYOK
        )
        settings.openrouter.selection_alias = _derive_openrouter_selection_alias(
            settings.openrouter.llm_model,
            settings.openrouter.selected_source,
        )
        return settings

    if model == TranslationModel.DEEPSEEK_V4_PRO:
        settings.openrouter.provider_routing = OpenRouterProviderRouting.DEFAULT
        settings.provider.llm = LLMProviderName.DEEPSEEK
        settings.deepseek.llm_model = DeepSeekLLMModel.DEEPSEEK_V4_PRO
        return settings

    if model in (TranslationModel.GPT_6_LUNA, TranslationModel.GPT_61_SOL):
        settings.openrouter.provider_routing = OpenRouterProviderRouting.DEFAULT
        settings.provider.llm = LLMProviderName.OPENAI
        settings.openai.llm_model = (
            OpenAILLMModel.GPT_61_SOL
            if model == TranslationModel.GPT_61_SOL
            else OpenAILLMModel.GPT_6_LUNA
        )
        return settings

    if model == TranslationModel.GEMINI_3_FLASH:
        settings.provider.llm = LLMProviderName.GEMINI
        settings.openrouter.provider_routing = OpenRouterProviderRouting.DEFAULT
        settings.gemini.llm_model = GeminiLLMModel.GEMINI_3_FLASH
        return settings

    if model == TranslationModel.GEMINI_31_FLASH_LITE:
        settings.provider.llm = LLMProviderName.GEMINI
        settings.openrouter.provider_routing = OpenRouterProviderRouting.DEFAULT
        settings.gemini.llm_model = GeminiLLMModel.GEMINI_31_FLASH_LITE
        return settings

    if model == TranslationModel.LOCAL_LLM:
        settings.provider.llm = LLMProviderName.LOCAL_LLM
        settings.openrouter.provider_routing = OpenRouterProviderRouting.DEFAULT
        return settings

    if model == TranslationModel.DEEPL:
        settings.provider.llm = LLMProviderName.DEEPL
        settings.openrouter.provider_routing = OpenRouterProviderRouting.DEFAULT
        return settings

    if model == TranslationModel.GOOGLE_TRANSLATE:
        settings.provider.llm = LLMProviderName.GOOGLE_TRANSLATE
        settings.openrouter.provider_routing = OpenRouterProviderRouting.DEFAULT
        return settings

    if model == TranslationModel.INDEX_TRANSLATE:
        settings.provider.llm = LLMProviderName.INDEX_TRANSLATE
        settings.openrouter.provider_routing = OpenRouterProviderRouting.DEFAULT
        return settings

    if model == TranslationModel.BING:
        settings.provider.llm = LLMProviderName.BING
        settings.openrouter.provider_routing = OpenRouterProviderRouting.DEFAULT
        return settings

    if model == TranslationModel.PAPAGO:
        settings.provider.llm = LLMProviderName.PAPAGO
        settings.openrouter.provider_routing = OpenRouterProviderRouting.DEFAULT
        return settings

    settings.provider.llm = LLMProviderName.QWEN
    settings.openrouter.provider_routing = OpenRouterProviderRouting.DEFAULT
    settings.qwen.llm_model = QwenLLMModel.QWEN_35_PLUS
    return settings


def _ensure_mapping_block(data: dict[str, Any], key: str) -> tuple[dict[str, Any], bool]:
    block = data.get(key)
    if isinstance(block, dict):
        return block, False
    block = {}
    data[key] = block
    return block, True


def _set_mapping_value(mapping: dict[str, Any], key: str, value: object) -> bool:
    if mapping.get(key) == value:
        return False
    mapping[key] = value
    return True


def _apply_materialized_translation_to_data(
    data: dict[str, Any],
    translation: TranslationSettings,
) -> bool:
    provider_data, changed = _ensure_mapping_block(data, "provider")
    openrouter_data, block_changed = _ensure_mapping_block(data, "openrouter")
    changed = changed or block_changed
    gemini_data, block_changed = _ensure_mapping_block(data, "gemini")
    changed = changed or block_changed
    qwen_data, block_changed = _ensure_mapping_block(data, "qwen")
    changed = changed or block_changed
    deepseek_data, block_changed = _ensure_mapping_block(data, "deepseek")
    changed = changed or block_changed
    openai_data, block_changed = _ensure_mapping_block(data, "openai")
    changed = changed or block_changed

    translation = _normalize_translation_settings(
        model=_parse_translation_model(translation.model),
        connection=_parse_translation_connection(translation.connection),
        history=translation.connection_history,
    )

    if translation.model == TranslationModel.GEMMA4:
        selected_source = (
            OpenRouterCredentialSource.MANAGED
            if translation.connection == TranslationConnection.MANAGED
            else OpenRouterCredentialSource.BYOK
        )
        selection_alias = _derive_openrouter_selection_alias(
            OpenRouterLLMModel.GEMMA_4_26B_A4B_IT,
            selected_source,
        )
        changed |= _set_mapping_value(provider_data, "llm", LLMProviderName.OPENROUTER.value)
        changed |= _set_mapping_value(
            openrouter_data,
            "llm_model",
            OpenRouterLLMModel.GEMMA_4_26B_A4B_IT.value,
        )
        changed |= _set_mapping_value(
            openrouter_data,
            "provider_routing",
            OpenRouterProviderRouting.DEFAULT.value,
        )
        changed |= _set_mapping_value(openrouter_data, "selected_source", selected_source.value)
        changed |= _set_mapping_value(openrouter_data, "selection_alias", selection_alias.value)
        return changed

    if translation.model == TranslationModel.DEEPSEEK_V4_FLASH:
        if translation.connection == TranslationConnection.OFFICIAL_BYOK:
            changed |= _set_mapping_value(provider_data, "llm", LLMProviderName.DEEPSEEK.value)
            changed |= _set_mapping_value(
                openrouter_data,
                "provider_routing",
                OpenRouterProviderRouting.DEFAULT.value,
            )
            changed |= _set_mapping_value(
                deepseek_data,
                "llm_model",
                DeepSeekLLMModel.DEEPSEEK_V4_FLASH.value,
            )
            return changed
        selected_source = (
            OpenRouterCredentialSource.MANAGED
            if translation.connection
            in (TranslationConnection.MANAGED, TranslationConnection.MANAGED_CHINA)
            else OpenRouterCredentialSource.BYOK
        )
        provider_routing = (
            OpenRouterProviderRouting.DEEPSEEK_ONLY
            if translation.connection == TranslationConnection.MANAGED_CHINA
            else OpenRouterProviderRouting.DEFAULT
        )
        selection_alias = _derive_openrouter_selection_alias(
            OpenRouterLLMModel.DEEPSEEK_V4_FLASH,
            selected_source,
        )
        changed |= _set_mapping_value(provider_data, "llm", LLMProviderName.OPENROUTER.value)
        changed |= _set_mapping_value(
            openrouter_data,
            "llm_model",
            OpenRouterLLMModel.DEEPSEEK_V4_FLASH.value,
        )
        changed |= _set_mapping_value(
            openrouter_data,
            "provider_routing",
            provider_routing.value,
        )
        changed |= _set_mapping_value(openrouter_data, "selected_source", selected_source.value)
        changed |= _set_mapping_value(openrouter_data, "selection_alias", selection_alias.value)
        return changed

    if translation.model == TranslationModel.DEEPSEEK_V4_PRO:
        changed |= _set_mapping_value(
            openrouter_data,
            "provider_routing",
            OpenRouterProviderRouting.DEFAULT.value,
        )
        changed |= _set_mapping_value(provider_data, "llm", LLMProviderName.DEEPSEEK.value)
        changed |= _set_mapping_value(
            deepseek_data,
            "llm_model",
            DeepSeekLLMModel.DEEPSEEK_V4_PRO.value,
        )
        return changed

    if translation.model in (TranslationModel.GPT_6_LUNA, TranslationModel.GPT_61_SOL):
        changed |= _set_mapping_value(
            openrouter_data,
            "provider_routing",
            OpenRouterProviderRouting.DEFAULT.value,
        )
        changed |= _set_mapping_value(provider_data, "llm", LLMProviderName.OPENAI.value)
        changed |= _set_mapping_value(
            openai_data,
            "llm_model",
            (
                OpenAILLMModel.GPT_61_SOL
                if translation.model == TranslationModel.GPT_61_SOL
                else OpenAILLMModel.GPT_6_LUNA
            ).value,
        )
        return changed

    if translation.model == TranslationModel.GEMINI_3_FLASH:
        changed |= _set_mapping_value(provider_data, "llm", LLMProviderName.GEMINI.value)
        changed |= _set_mapping_value(
            openrouter_data,
            "provider_routing",
            OpenRouterProviderRouting.DEFAULT.value,
        )
        changed |= _set_mapping_value(
            gemini_data,
            "llm_model",
            GeminiLLMModel.GEMINI_3_FLASH.value,
        )
        return changed

    if translation.model == TranslationModel.GEMINI_31_FLASH_LITE:
        changed |= _set_mapping_value(provider_data, "llm", LLMProviderName.GEMINI.value)
        changed |= _set_mapping_value(
            openrouter_data,
            "provider_routing",
            OpenRouterProviderRouting.DEFAULT.value,
        )
        changed |= _set_mapping_value(
            gemini_data,
            "llm_model",
            GeminiLLMModel.GEMINI_31_FLASH_LITE.value,
        )
        return changed

    if translation.model == TranslationModel.LOCAL_LLM:
        changed |= _set_mapping_value(provider_data, "llm", LLMProviderName.LOCAL_LLM.value)
        return changed

    if translation.model == TranslationModel.INDEX_TRANSLATE:
        changed |= _set_mapping_value(provider_data, "llm", LLMProviderName.INDEX_TRANSLATE.value)
        return changed

    changed |= _set_mapping_value(provider_data, "llm", LLMProviderName.QWEN.value)
    changed |= _set_mapping_value(
        openrouter_data,
        "provider_routing",
        OpenRouterProviderRouting.DEFAULT.value,
    )
    changed |= _set_mapping_value(qwen_data, "llm_model", QwenLLMModel.QWEN_35_PLUS.value)
    return changed


def _infer_qwen_region_from_legacy_asr_endpoint(value: object) -> QwenRegion | None:
    if not isinstance(value, str):
        return None
    normalized = value.strip().lower()
    if not normalized:
        return None
    if "dashscope-intl.aliyuncs.com" in normalized:
        return QwenRegion.SINGAPORE
    if "dashscope.aliyuncs.com" in normalized:
        return QwenRegion.BEIJING
    return None


def _parse_qwen_region(value: object, *, legacy_asr_endpoint: object = None) -> QwenRegion:
    if isinstance(value, str):
        normalized = value.strip()
        try:
            return QwenRegion(normalized)
        except ValueError:
            pass
    inferred = _infer_qwen_region_from_legacy_asr_endpoint(legacy_asr_endpoint)
    if inferred is not None:
        return inferred
    return QwenRegion.BEIJING


def _shared_default_prompt() -> str:
    from puripuly_heart.config.prompts import load_prompt_for_provider

    return load_prompt_for_provider(LLMProviderName.GEMINI.value)


# sha256 of earlier STOCK default prompts (whitespace-normalized). A saved
# prompt that is exactly one of these was never customized, so it follows the
# current default; any edited prompt is left alone.
_PREVIOUS_DEFAULT_PROMPT_SHA256 = frozenset({
    "9badb2a6aa2dca63f57eef67bdd46d8ecbe171b0eff951d1fced92377df8ba6e",
})


def _prompt_sha256(text: str) -> str:
    import hashlib

    lines = (text or "").replace("\r", "").strip().split("\n")
    normalized = "\n".join(line.rstrip() for line in lines)
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


def ensure_prompt_defaults(settings: AppSettings) -> AppSettings:
    system_prompt_empty = not settings.system_prompt.strip()
    if system_prompt_empty or (
        _prompt_sha256(settings.system_prompt) in _PREVIOUS_DEFAULT_PROMPT_SHA256
    ):
        prompt = _shared_default_prompt()
        settings.system_prompt = prompt
    settings.system_prompts = {}
    return settings


def detect_system_locale() -> str | None:
    try:
        return locale.getlocale()[0]
    except (ValueError, locale.Error):
        return None


def _normalize_first_run_locale(system_locale: str | None) -> str:
    if system_locale is None:
        return ""
    normalized = system_locale.strip()
    if not normalized:
        return ""
    normalized = normalized.split(".", maxsplit=1)[0]
    normalized = normalized.split("@", maxsplit=1)[0]
    return normalized.replace("_", "-").casefold()


def resolve_first_run_ui_locale(system_locale: str | None) -> str:
    normalized = _normalize_first_run_locale(system_locale)
    if normalized == "ko" or normalized.startswith("ko-") or normalized.startswith("korean"):
        return "ko"
    if normalized == "ja" or normalized.startswith("ja-") or normalized.startswith("japanese"):
        return "ja"
    if normalized == "zh" or normalized.startswith("zh-") or normalized.startswith("chinese"):
        return "zh-CN"
    if normalized == "ru" or normalized.startswith("ru-") or normalized.startswith("russian"):
        return "ru"
    return "en"


def _detect_china_timezone() -> bool:
    """Return True if the system timezone is China Standard Time."""
    try:
        import subprocess
        result = subprocess.run(["tzutil", "/g"], capture_output=True, text=True, timeout=3)
        return "China Standard Time" in result.stdout
    except Exception:
        return False


def _ui_locale_root(ui_data: Any) -> str:
    """Language root of the UI locale ('zh-CN' -> 'zh') for native-reader defaults."""
    raw = str(ui_data.get("locale", "") or "")
    return raw.lower().replace("_", "-").split("-")[0]


def new_settings_for_first_run(system_locale: str | None = None) -> AppSettings:
    if system_locale is None:
        system_locale = detect_system_locale()
    settings = AppSettings()
    settings.ui.locale = resolve_first_run_ui_locale(system_locale)
    # Native readers don't want the reading line for their own language.
    own_root = _ui_locale_root({"locale": settings.ui.locale})
    settings.overlay.show_pinyin = own_root != "zh"
    settings.overlay.show_romaji = own_root != "ja"
    settings.overlay.show_romaja = own_root != "ko"
    settings.ui.chat_show_pinyin = own_root != "zh"
    settings.ui.chat_show_romaji = own_root != "ja"
    settings.ui.chat_show_romaja = own_root != "ko"
    ensure_prompt_defaults(settings)
    # If the user is on a China timezone, default to Bing (Google is blocked there)
    normalized_locale = _normalize_first_run_locale(system_locale)
    is_china = _detect_china_timezone() or normalized_locale.startswith("zh-cn")
    if is_china:
        settings.translation.model = TranslationModel.BING
        settings.provider.llm = LLMProviderName.BING
    settings.validate()
    return settings


def _parse_custom_terms(value: object) -> dict[str, list[str]]:
    if value is None:
        return {}
    if not isinstance(value, dict):
        raise ValueError("custom_terms must be a dict[str, list[str]]")

    out: dict[str, list[str]] = {}
    for language, terms in value.items():
        if not isinstance(language, str):
            raise ValueError("custom_terms keys must be strings")
        if not isinstance(terms, list):
            raise ValueError("custom_terms values must be lists of strings")

        normalized_terms: list[str] = []
        seen_terms: set[str] = set()
        for term in terms:
            if not isinstance(term, str):
                raise ValueError("custom_terms values must be lists of strings")
            normalized_term = term.strip()
            if not normalized_term or normalized_term in seen_terms:
                continue
            if len(normalized_terms) >= MAX_CUSTOM_VOCAB_TERMS:
                break
            seen_terms.add(normalized_term)
            normalized_terms.append(normalized_term)

        out[language] = normalized_terms
    return out


def _coerce_int(value: object, fallback: int) -> int:
    try:
        return int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return fallback


def _normalize_internal_sample_rate_hz(value: object) -> int:
    normalized = _coerce_int(value, STT_INTERNAL_SAMPLE_RATE_HZ)
    if normalized == 8000:
        return STT_INTERNAL_SAMPLE_RATE_HZ
    return normalized


def _parse_optional_str(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    normalized = value.strip()
    return normalized or None


def _parse_bool(value: object, fallback: bool = False) -> bool:
    if isinstance(value, bool):
        return value
    return fallback


def _parse_non_negative_int(value: object, fallback: int = 0) -> int:
    if type(value) is not int:
        return fallback
    if value < 0:
        return fallback
    return value


def _parse_utc_iso8601_timestamp(value: object) -> str | None:
    if not isinstance(value, str):
        return None
    normalized = value.strip()
    if not normalized:
        return None
    parse_value = f"{normalized[:-1]}+00:00" if normalized.endswith("Z") else normalized
    try:
        parsed = datetime.fromisoformat(parse_value)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        return None
    if parsed.utcoffset() != timezone.utc.utcoffset(parsed):
        return None
    return normalized


def _parse_optional_float(value: object) -> float | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None


def _parse_optional_int(value: object) -> int | None:
    if value is None or isinstance(value, bool):
        return None
    try:
        return int(value)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return None


def _normalize_peer_block(data: dict[str, Any], key: str, default_block: dict[str, Any]) -> bool:
    if isinstance(data.get(key), dict):
        return False
    data[key] = copy.deepcopy(default_block)
    return True


def _migrate_settings_dict(raw: dict[str, Any]) -> tuple[dict[str, Any], bool]:
    data: dict[str, Any] = copy.deepcopy(raw)
    changed = False
    peer_block_defaults: dict[str, dict[str, Any]] = {
        "peer_qwen_asr_stt": {"model": None, "region": None},
        "peer_soniox_stt": {
            "model": None,
            "endpoint": None,
            "keepalive_interval_s": None,
            "trailing_silence_ms": None,
        },
    }

    version = _coerce_int(data.get("settings_version"), 1)
    if version < 1:
        version = 1

    if version < 2:
        llm_data = data.get("llm")
        if not isinstance(llm_data, dict):
            llm_data = {}
            data["llm"] = llm_data
            changed = True

        concurrency_limit = _coerce_int(llm_data.get("concurrency_limit"), 1)
        # Preserve explicit custom limits (>1), migrate legacy default 1 to new default 2.
        if concurrency_limit <= 1:
            llm_data["concurrency_limit"] = 2
            changed = True

        version = 2

    if version < 3:
        desktop_audio_data = data.get("desktop_audio")
        if not isinstance(desktop_audio_data, dict):
            desktop_audio_data = {}
            data["desktop_audio"] = desktop_audio_data
            changed = True
        if desktop_audio_data.get("vad_speech_threshold") != 0.6:
            desktop_audio_data["vad_speech_threshold"] = 0.6
            changed = True
        version = 3

    if version < 4:
        raw_provider_data = data.get("provider")
        if raw_provider_data is None:
            provider_data = {}
            data["provider"] = provider_data
            changed = True
        elif isinstance(raw_provider_data, dict):
            provider_data = raw_provider_data
        else:
            provider_data = {
                "stt": STTProviderName.DEEPGRAM.value,
                "llm": LLMProviderName.GEMINI.value,
            }
            data["provider"] = provider_data
            changed = True

        if "peer_stt" not in provider_data:
            provider_data["peer_stt"] = STTProviderName.DEEPGRAM.value
            changed = True

        for key, default_block in peer_block_defaults.items():
            if _normalize_peer_block(data, key, default_block):
                changed = True

        version = 4

    if version < 5:
        openrouter_data = data.get("openrouter")
        if not isinstance(openrouter_data, dict):
            data["openrouter"] = {
                "llm_model": OpenRouterLLMModel.GEMMA_4_26B_A4B_IT.value,
            }
            changed = True

        api_key_verified = data.get("api_key_verified")
        if not isinstance(api_key_verified, dict):
            api_key_verified = {}
            data["api_key_verified"] = api_key_verified
            changed = True
        if "openrouter" not in api_key_verified:
            api_key_verified["openrouter"] = False
            changed = True

        version = 5

    if version < 6:
        llm_data = data.get("llm")
        if not isinstance(llm_data, dict):
            llm_data = {}
            data["llm"] = llm_data
            changed = True

        concurrency_limit = _coerce_int(llm_data.get("concurrency_limit"), 2)
        # Migrate previous default-sized limits up to the faster default while preserving
        # explicit higher custom values.
        if concurrency_limit <= 2:
            llm_data["concurrency_limit"] = 5
            changed = True

        version = 6

    if version < 7:
        desktop_audio_data = data.get("desktop_audio")
        if (
            isinstance(desktop_audio_data, dict)
            and desktop_audio_data.get("vad_hangover_ms") == 900
        ):
            desktop_audio_data["vad_hangover_ms"] = 700
            changed = True

        version = 7

    if version < 8:
        desktop_audio_data = data.get("desktop_audio")
        if (
            isinstance(desktop_audio_data, dict)
            and desktop_audio_data.get("vad_hangover_ms") == 700
        ):
            desktop_audio_data["vad_hangover_ms"] = 600
            changed = True

        version = 8

    if version < 9:
        managed_identity_data = data.get("managed_identity")
        if not isinstance(managed_identity_data, dict):
            managed_identity_data = {}
            data["managed_identity"] = managed_identity_data
            changed = True

        if "installation_id" not in managed_identity_data:
            managed_identity_data["installation_id"] = ""
            changed = True
        if "release_token" not in managed_identity_data:
            managed_identity_data["release_token"] = None
            changed = True
        if "release_token_expires_at" not in managed_identity_data:
            managed_identity_data["release_token_expires_at"] = None
            changed = True

        version = 9

    if version < 10:
        openrouter_data = data.get("openrouter")
        if not isinstance(openrouter_data, dict):
            openrouter_data = {}
            data["openrouter"] = openrouter_data
            changed = True

        raw_selected_source = _get_raw_openrouter_selected_source(openrouter_data)
        normalized_selected_source = _parse_openrouter_credential_source(
            raw_selected_source,
            fallback=_default_openrouter_credential_source_value(data),
        )
        if openrouter_data.get("selected_source") != normalized_selected_source.value:
            openrouter_data["selected_source"] = normalized_selected_source.value
            changed = True
        if "credential_source" in openrouter_data:
            del openrouter_data["credential_source"]
            changed = True
        if "selected_credential_source" in openrouter_data:
            del openrouter_data["selected_credential_source"]
            changed = True

        version = 10

    if version < 11:
        openrouter_data = data.get("openrouter")
        if not isinstance(openrouter_data, dict):
            openrouter_data = {}
            data["openrouter"] = openrouter_data
            changed = True

        normalized_selected_source = _parse_openrouter_credential_source(
            _get_raw_openrouter_selected_source(openrouter_data),
            fallback=_default_openrouter_credential_source_value(data),
        )
        if (
            _default_openrouter_credential_source_value(data) == OpenRouterCredentialSource.BYOK
            and normalized_selected_source == OpenRouterCredentialSource.NONE
        ):
            normalized_selected_source = OpenRouterCredentialSource.BYOK
        if openrouter_data.get("selected_source") != normalized_selected_source.value:
            openrouter_data["selected_source"] = normalized_selected_source.value
            changed = True
        if "credential_source" in openrouter_data:
            del openrouter_data["credential_source"]
            changed = True
        if "selected_credential_source" in openrouter_data:
            del openrouter_data["selected_credential_source"]
            changed = True

        version = 11

    if version < 12:
        openrouter_data = data.get("openrouter")
        if not isinstance(openrouter_data, dict):
            openrouter_data = {}
            data["openrouter"] = openrouter_data
            changed = True

        normalized_broker_base_url = _parse_openrouter_broker_base_url(
            openrouter_data.get("broker_base_url")
        )
        if openrouter_data.get("broker_base_url") != normalized_broker_base_url:
            openrouter_data["broker_base_url"] = normalized_broker_base_url
            changed = True

        version = 12

    if version < 13:
        managed_identity_data = data.get("managed_identity")
        if not isinstance(managed_identity_data, dict):
            managed_identity_data = {}
            data["managed_identity"] = managed_identity_data
            changed = True

        if "verified_hardware_hash" not in managed_identity_data:
            managed_identity_data["verified_hardware_hash"] = None
            changed = True
        if "verified_hardware_hash_salt_version" not in managed_identity_data:
            managed_identity_data["verified_hardware_hash_salt_version"] = None
            changed = True

        version = 13

    if version < 14:
        audio_data = data.get("audio")
        if isinstance(audio_data, dict):
            raw_internal_sample_rate_hz = audio_data.get(
                "internal_sample_rate_hz", STT_INTERNAL_SAMPLE_RATE_HZ
            )
            normalized_internal_sample_rate_hz = _normalize_internal_sample_rate_hz(
                raw_internal_sample_rate_hz
            )
            if raw_internal_sample_rate_hz != normalized_internal_sample_rate_hz:
                audio_data["internal_sample_rate_hz"] = normalized_internal_sample_rate_hz
                changed = True

        version = 14

    if version < 15:
        openrouter_data = data.get("openrouter")
        if not isinstance(openrouter_data, dict):
            openrouter_data = {}
            data["openrouter"] = openrouter_data
            changed = True

        (
            normalized_openrouter_model,
            normalized_openrouter_selected_source,
            normalized_selection_alias,
        ) = _resolve_openrouter_main_selection(openrouter_data, data)
        normalized_selection_alias_value = (
            normalized_selection_alias.value if normalized_selection_alias is not None else None
        )
        if openrouter_data.get("llm_model") != normalized_openrouter_model.value:
            openrouter_data["llm_model"] = normalized_openrouter_model.value
            changed = True
        if openrouter_data.get("selected_source") != normalized_openrouter_selected_source.value:
            openrouter_data["selected_source"] = normalized_openrouter_selected_source.value
            changed = True
        if openrouter_data.get("selection_alias") != normalized_selection_alias_value:
            openrouter_data["selection_alias"] = normalized_selection_alias_value
            changed = True

        normalized_fallback_selection_alias = _parse_openrouter_fallback_selection_alias(
            openrouter_data.get("fallback_selection_alias")
        )
        if (
            openrouter_data.get("fallback_selection_alias")
            != normalized_fallback_selection_alias.value
        ):
            openrouter_data["fallback_selection_alias"] = normalized_fallback_selection_alias.value
            changed = True

        version = 15

    if version < 16:
        managed_identity_data = data.get("managed_identity")
        if not isinstance(managed_identity_data, dict):
            managed_identity_data = {}
            data["managed_identity"] = managed_identity_data
            changed = True

        for key in (
            "active_managed_credential_ref",
            "active_managed_expires_at",
            "founder_letter_seen_credential_ref",
        ):
            if key not in managed_identity_data:
                managed_identity_data[key] = None
                changed = True

        version = 16

    if version < 17:
        audio_data = data.get("audio")
        if isinstance(audio_data, dict):
            input_host_api = audio_data.get("input_host_api")
            if (
                isinstance(input_host_api, str)
                and input_host_api.strip() == WINDOWS_DIRECTSOUND_HOST_API
                and input_host_api != WINDOWS_DIRECTSOUND_HOST_API
            ):
                audio_data["input_host_api"] = WINDOWS_DIRECTSOUND_HOST_API
                changed = True

        version = 17

    if version < 18:
        osc_data = data.get("osc")
        if isinstance(osc_data, dict):
            if "cooldown_s" in osc_data:
                osc_data.pop("cooldown_s")
                changed = True
            if "ttl_s" in osc_data:
                osc_data.pop("ttl_s")
                changed = True

        version = 18

    if version < 19:
        prompt = _shared_default_prompt()
        data["system_prompt"] = prompt
        changed = True
        version = 19

    if version < 20:
        changed = True
        version = 20

    if version < 21:
        desktop_audio_data = data.get("desktop_audio")
        if not isinstance(desktop_audio_data, dict):
            desktop_audio_data = {}
            data["desktop_audio"] = desktop_audio_data
            changed = True
        if desktop_audio_data.get("vad_hangover_ms") != DEFAULT_DESKTOP_AUDIO_VAD_HANGOVER_MS:
            desktop_audio_data["vad_hangover_ms"] = DEFAULT_DESKTOP_AUDIO_VAD_HANGOVER_MS
            changed = True
        version = 21

    if version < 22:
        if _normalize_local_llm_data(data):
            changed = True
        version = 22

    if version < 23:
        managed_identity_data = data.get("managed_identity")
        if not isinstance(managed_identity_data, dict):
            managed_identity_data = {}
            data["managed_identity"] = managed_identity_data
            changed = True

        raw_referral_id = managed_identity_data.get("referral_id")
        normalized_referral_id = normalize_owned_referral_id(raw_referral_id)
        if "referral_id" not in managed_identity_data or raw_referral_id != normalized_referral_id:
            managed_identity_data["referral_id"] = normalized_referral_id
            changed = True

        version = 23

    if version < 24:
        changed = True
        version = 24

    if version < 25:
        # Adopt the new overlay defaults for existing configs (one-time): lock the
        # desktop overlay by default, default to single-turn, and enable auto VR/
        # desktop switching. Users can change any of these afterward.
        overlay_data = data.get("overlay")
        if not isinstance(overlay_data, dict):
            overlay_data = {}
            data["overlay"] = overlay_data
        desktop_flet_data = overlay_data.get("desktop_flet")
        if not isinstance(desktop_flet_data, dict):
            desktop_flet_data = {}
            overlay_data["desktop_flet"] = desktop_flet_data
        desktop_flet_data["locked"] = True
        overlay_data["single_turn_mode"] = True
        overlay_data["auto_switch"] = True
        changed = True
        version = 25

    if version < 26:
        # Peer voice now translates into the user's own ("You Speak"/source)
        # language by default. The separate peer-target control was never actually
        # shown in the UI, so any stored peer_target_language is a stale default
        # (typically "en"), not a deliberate choice — clear it so the peer target
        # follows the source language. Users can set an explicit peer target via the
        # now-visible control afterward.
        languages_data = data.get("languages")
        if isinstance(languages_data, dict):
            if languages_data.get("peer_target_language"):
                languages_data["peer_target_language"] = ""
                changed = True
            presets_data = languages_data.get("presets")
            if isinstance(presets_data, list):
                for preset_data in presets_data:
                    if isinstance(preset_data, dict) and preset_data.get("peer_target_language"):
                        preset_data["peer_target_language"] = ""
                        changed = True
        version = 26

    if version < 27:
        # v26 cleared the stale peer_target pins, but the dashboard was still
        # persisting the *effective* peer target (peer_target or source), which
        # re-pinned it (e.g. to "en" after ever touching an English-source preset).
        # That persistence is now fixed to store the raw value; re-clear the pins
        # one more time so existing configs actually follow the source language.
        languages_data = data.get("languages")
        if isinstance(languages_data, dict):
            if languages_data.get("peer_target_language"):
                languages_data["peer_target_language"] = ""
                changed = True
            presets_data = languages_data.get("presets")
            if isinstance(presets_data, list):
                for preset_data in presets_data:
                    if isinstance(preset_data, dict) and preset_data.get("peer_target_language"):
                        preset_data["peer_target_language"] = ""
                        changed = True
        version = 27

    if version < 28:
        # The managed OpenRouter trial is retired, but configs created
        # before r192 defaulted to provider.llm=openrouter with the managed source — which
        # made fresh installs surface "managed credits expired" prompts. Move anyone still
        # on the managed source to the free web translator (Bing in China, else Google).
        provider_data = data.get("provider")
        openrouter_data = data.get("openrouter")
        selected_source = (
            openrouter_data.get("selected_source") if isinstance(openrouter_data, dict) else None
        )
        selection_alias = (
            openrouter_data.get("selection_alias") if isinstance(openrouter_data, dict) else None
        )
        alias_is_managed = isinstance(selection_alias, str) and "managed" in selection_alias
        stored_llm = provider_data.get("llm") if isinstance(provider_data, dict) else None
        if selected_source == "managed" or alias_is_managed:
            if isinstance(openrouter_data, dict):
                openrouter_data["selected_source"] = "none"
                # A managed selection_alias would resolve the source back to managed on
                # the next save — clear it too.
                openrouter_data["selection_alias"] = None
            changed = True
            if stored_llm == "openrouter" and isinstance(provider_data, dict):
                free_model = "bing" if _detect_china_timezone() else "google_translate"
                provider_data["llm"] = free_model
                translation_data = data.get("translation")
                if not isinstance(translation_data, dict):
                    translation_data = {}
                    data["translation"] = translation_data
                translation_data["model"] = free_model
                translation_data["connection"] = "free_web"
        version = 28

    if version < 29:
        # Fresh installs created at v26-v28 never ran the v26/v27 peer-target
        # cleanups, so the old dataclass default peer_target_language="ko"
        # survived and silently translated every peer message into Korean with
        # no UI way to notice why. Clear the pin unless the user actually
        # speaks Korean (source=ko), in which case "ko" is indistinguishable
        # from follow-source anyway.
        languages_data = data.get("languages")
        if isinstance(languages_data, dict):
            source_lang = str(languages_data.get("source_language", ""))
            if languages_data.get("peer_target_language") == "ko" and source_lang != "ko":
                languages_data["peer_target_language"] = ""
                changed = True
            presets_data = languages_data.get("presets")
            if isinstance(presets_data, list):
                for preset_data in presets_data:
                    if (
                        isinstance(preset_data, dict)
                        and preset_data.get("peer_target_language") == "ko"
                        and str(preset_data.get("source_language", "")) != "ko"
                    ):
                        preset_data["peer_target_language"] = ""
                        changed = True
        version = 29

    if _normalize_local_llm_data(data):
        changed = True

    stt_data = data.get("stt")
    if not isinstance(stt_data, dict):
        stt_data = {}
        data["stt"] = stt_data
        changed = True

    audio_data = data.get("audio")
    if isinstance(audio_data, dict):
        raw_internal_sample_rate_hz = audio_data.get(
            "internal_sample_rate_hz", STT_INTERNAL_SAMPLE_RATE_HZ
        )
        normalized_internal_sample_rate_hz = _normalize_internal_sample_rate_hz(
            raw_internal_sample_rate_hz
        )
        if raw_internal_sample_rate_hz != normalized_internal_sample_rate_hz:
            audio_data["internal_sample_rate_hz"] = normalized_internal_sample_rate_hz
            changed = True

    if "custom_terms" not in stt_data:
        stt_data["custom_terms"] = _default_custom_terms()
        changed = True

    if "custom_vocabulary_enabled" not in stt_data:
        normalized_custom_terms = _parse_custom_terms(stt_data.get("custom_terms"))
        stt_data["custom_vocabulary_enabled"] = any(
            bool(terms) for terms in normalized_custom_terms.values()
        )
        changed = True

    raw_provider_data = data.get("provider")
    provider_data: dict[str, Any] | None
    if raw_provider_data is None:
        provider_data = {}
        data["provider"] = provider_data
        changed = True
    elif not isinstance(raw_provider_data, dict):
        provider_data = {
            "stt": STTProviderName.DEEPGRAM.value,
            "llm": LLMProviderName.GEMINI.value,
        }
        data["provider"] = provider_data
        changed = True
    else:
        provider_data = raw_provider_data

    if isinstance(provider_data, dict) and "stt" in provider_data:
        raw_stt_provider = provider_data.get("stt")
        normalized_stt_provider = _parse_stt_provider(str(raw_stt_provider)).value
        if raw_stt_provider != normalized_stt_provider:
            provider_data["stt"] = normalized_stt_provider
            changed = True
    if isinstance(provider_data, dict) and "peer_stt" not in provider_data:
        provider_data["peer_stt"] = STTProviderName.DEEPGRAM.value
        changed = True
    if isinstance(provider_data, dict) and "peer_stt" in provider_data:
        raw_peer_provider = provider_data.get("peer_stt")
        normalized_peer_provider = _parse_peer_stt_provider(str(raw_peer_provider)).value
        if raw_peer_provider != normalized_peer_provider:
            provider_data["peer_stt"] = normalized_peer_provider
            changed = True

    if "peer_deepgram_stt" in data:
        del data["peer_deepgram_stt"]
        changed = True

    for key, default_block in peer_block_defaults.items():
        if _normalize_peer_block(data, key, default_block):
            changed = True

    # Keep schema at v2 but backfill Soniox legacy default model upgrade.
    soniox_data = data.get("soniox_stt")
    if isinstance(soniox_data, dict):
        model = soniox_data.get("model")
        # Preserve explicit custom model values and only upgrade earlier defaults.
        if isinstance(model, str) and model.strip() in ("stt-rt-v3", "stt-rt-v4", "stt-rt-v5"):
            soniox_data["model"] = "stt-rt-v6"
            changed = True

    gemini_data = data.get("gemini")
    if not isinstance(gemini_data, dict):
        gemini_data = {}
        data["gemini"] = gemini_data
        changed = True

    raw_gemini_model = gemini_data.get("llm_model")
    normalized_gemini_model = _parse_gemini_llm_model(raw_gemini_model).value
    if raw_gemini_model != normalized_gemini_model:
        gemini_data["llm_model"] = normalized_gemini_model
        changed = True

    openrouter_data = data.get("openrouter")
    if not isinstance(openrouter_data, dict):
        openrouter_data = {}
        data["openrouter"] = openrouter_data
        changed = True

    (
        normalized_openrouter_model,
        normalized_openrouter_selected_source,
        normalized_selection_alias,
    ) = _resolve_openrouter_main_selection(openrouter_data, data)
    normalized_selection_alias_value = (
        normalized_selection_alias.value if normalized_selection_alias is not None else None
    )
    if openrouter_data.get("llm_model") != normalized_openrouter_model.value:
        openrouter_data["llm_model"] = normalized_openrouter_model.value
        changed = True

    raw_openrouter_routing_mode = openrouter_data.get("routing_mode")
    normalized_openrouter_routing_mode = _parse_openrouter_routing_mode(
        raw_openrouter_routing_mode
    ).value
    if raw_openrouter_routing_mode != normalized_openrouter_routing_mode:
        openrouter_data["routing_mode"] = normalized_openrouter_routing_mode
        changed = True

    raw_openrouter_provider_routing = openrouter_data.get("provider_routing")
    normalized_openrouter_provider_routing = _parse_openrouter_provider_routing(
        raw_openrouter_provider_routing
    ).value
    if raw_openrouter_provider_routing != normalized_openrouter_provider_routing:
        openrouter_data["provider_routing"] = normalized_openrouter_provider_routing
        changed = True

    if openrouter_data.get("selected_source") != normalized_openrouter_selected_source.value:
        openrouter_data["selected_source"] = normalized_openrouter_selected_source.value
        changed = True
    if openrouter_data.get("selection_alias") != normalized_selection_alias_value:
        openrouter_data["selection_alias"] = normalized_selection_alias_value
        changed = True
    if "credential_source" in openrouter_data:
        del openrouter_data["credential_source"]
        changed = True
    if "selected_credential_source" in openrouter_data:
        del openrouter_data["selected_credential_source"]
        changed = True

    raw_fallback_selection_alias = openrouter_data.get("fallback_selection_alias")
    normalized_fallback_selection_alias = _parse_openrouter_fallback_selection_alias(
        raw_fallback_selection_alias
    )
    if raw_fallback_selection_alias != normalized_fallback_selection_alias.value:
        openrouter_data["fallback_selection_alias"] = normalized_fallback_selection_alias.value
        changed = True

    raw_openrouter_broker_base_url = openrouter_data.get("broker_base_url")
    normalized_openrouter_broker_base_url = _parse_openrouter_broker_base_url(
        raw_openrouter_broker_base_url
    )
    if raw_openrouter_broker_base_url != normalized_openrouter_broker_base_url:
        openrouter_data["broker_base_url"] = normalized_openrouter_broker_base_url
        changed = True

    qwen_data = data.get("qwen")
    if not isinstance(qwen_data, dict):
        qwen_data = {}
        data["qwen"] = qwen_data
        changed = True

    qwen_asr_data = data.get("qwen_asr_stt")
    qwen_asr_endpoint = qwen_asr_data.get("endpoint") if isinstance(qwen_asr_data, dict) else None

    raw_qwen_region = qwen_data.get("region")
    normalized_qwen_region = _parse_qwen_region(
        raw_qwen_region,
        legacy_asr_endpoint=qwen_asr_endpoint,
    ).value
    if raw_qwen_region != normalized_qwen_region:
        qwen_data["region"] = normalized_qwen_region
        changed = True

    raw_qwen_model = qwen_data.get("llm_model")
    normalized_qwen_model = _parse_qwen_llm_model(raw_qwen_model).value
    if raw_qwen_model != normalized_qwen_model:
        qwen_data["llm_model"] = normalized_qwen_model
        changed = True

    deepseek_data = data.get("deepseek")
    if not isinstance(deepseek_data, dict):
        deepseek_data = {}
        data["deepseek"] = deepseek_data
        changed = True

    raw_deepseek_model = deepseek_data.get("llm_model")
    normalized_deepseek_model = _parse_deepseek_llm_model(raw_deepseek_model).value
    if raw_deepseek_model != normalized_deepseek_model:
        deepseek_data["llm_model"] = normalized_deepseek_model
        changed = True

    openai_data = data.get("openai")
    if not isinstance(openai_data, dict):
        openai_data = {}
        data["openai"] = openai_data
        changed = True

    raw_openai_model = openai_data.get("llm_model")
    normalized_openai_model = _parse_openai_llm_model(raw_openai_model).value
    if raw_openai_model != normalized_openai_model:
        openai_data["llm_model"] = normalized_openai_model
        changed = True

    translation_data = data.get("translation") if isinstance(data.get("translation"), dict) else {}
    translation_history = _parse_translation_connection_history(
        translation_data.get("connection_history") if isinstance(translation_data, dict) else None
    )
    if _translation_data_has_valid_model(translation_data):
        normalized_translation_settings = _normalize_translation_settings(
            model=_parse_translation_model(translation_data.get("model")),
            connection=_parse_translation_connection(translation_data.get("connection")),
            history=translation_history,
        )
    else:
        normalized_translation_settings = _derive_translation_settings_from_runtime_values(
            provider_llm=_parse_llm_provider(
                provider_data.get("llm", LLMProviderName.GEMINI.value)
            ),
            openrouter_model=_parse_openrouter_llm_model(openrouter_data.get("llm_model")),
            openrouter_selected_source=_parse_openrouter_credential_source(
                openrouter_data.get("selected_source"),
                fallback=_default_openrouter_credential_source_value(data),
            ),
            openrouter_provider_routing=_parse_openrouter_provider_routing(
                openrouter_data.get("provider_routing")
            ),
            gemini_model=_parse_gemini_llm_model(gemini_data.get("llm_model")),
            qwen_model=_parse_qwen_llm_model(qwen_data.get("llm_model")),
            deepseek_model=_parse_deepseek_llm_model(deepseek_data.get("llm_model")),
            openai_model=_parse_openai_llm_model(openai_data.get("llm_model")),
            history=translation_history,
        )
    normalized_translation_data = _translation_settings_to_dict(normalized_translation_settings)
    if data.get("translation") != normalized_translation_data:
        data["translation"] = normalized_translation_data
        changed = True
    if _apply_materialized_translation_to_data(data, normalized_translation_settings):
        changed = True

    api_key_verified_data = data.get("api_key_verified")
    if not isinstance(api_key_verified_data, dict):
        api_key_verified_data = {}
        data["api_key_verified"] = api_key_verified_data
        changed = True
    if "deepseek" not in api_key_verified_data:
        api_key_verified_data["deepseek"] = False
        changed = True
    if "openai" not in api_key_verified_data:
        api_key_verified_data["openai"] = False
        changed = True

    overlay_data = data.get("overlay")
    if not isinstance(overlay_data, dict):
        overlay_data = {}
        data["overlay"] = overlay_data
        changed = True

    overlay_calibration_data = overlay_data.get("calibration")
    if not isinstance(overlay_calibration_data, dict):
        overlay_calibration_data = {}

    legacy_overlay_calibration_data = data.get("overlay_calibration")
    if not isinstance(legacy_overlay_calibration_data, dict):
        legacy_overlay_calibration_data = {}

    normalized_overlay_calibration = OverlayCalibration().to_dict()
    normalized_overlay_calibration.update(legacy_overlay_calibration_data)
    normalized_overlay_calibration.update(overlay_calibration_data)
    if overlay_data.get("calibration") != normalized_overlay_calibration:
        overlay_data["calibration"] = normalized_overlay_calibration
        changed = True

    normalized_overlay_target = _parse_overlay_target(overlay_data.get("target"))
    if overlay_data.get("target") != normalized_overlay_target:
        overlay_data["target"] = normalized_overlay_target
        changed = True

    normalized_desktop_flet = _desktop_flet_settings_to_dict(
        _parse_desktop_flet_settings(overlay_data.get("desktop_flet"))
    )
    if overlay_data.get("desktop_flet") != normalized_desktop_flet:
        overlay_data["desktop_flet"] = normalized_desktop_flet
        changed = True

    ui_data = data.get("ui")
    if not isinstance(ui_data, dict):
        ui_data = {}
        data["ui"] = ui_data
        changed = True

    normalized_show_translation = bool(
        overlay_data.get("show_translation", ui_data.get("show_overlay_translation", True))
    )
    if overlay_data.get("show_translation") != normalized_show_translation:
        overlay_data["show_translation"] = normalized_show_translation
        changed = True

    normalized_show_peer_original = bool(
        overlay_data.get("show_peer_original", ui_data.get("show_overlay_peer_original", True))
    )
    if overlay_data.get("show_peer_original") != normalized_show_peer_original:
        overlay_data["show_peer_original"] = normalized_show_peer_original
        changed = True

    normalized_show_self = bool(overlay_data.get("show_self", True))
    if overlay_data.get("show_self") != normalized_show_self:
        overlay_data["show_self"] = normalized_show_self
        changed = True

    if "show_overlay_translation" in ui_data:
        del ui_data["show_overlay_translation"]
        changed = True

    if "show_overlay_peer_original" in ui_data:
        del ui_data["show_overlay_peer_original"]
        changed = True

    # overlay_enabled / peer_translation_enabled are now persisted (see to_dict) and
    # restored on launch, so they are intentionally NOT stripped here anymore.

    for stale_key in (
        "github_star_prompt_clicked",
        "github_star_prompt_last_shown_at",
        "github_star_prompt_show_count",
        "github_star_prompt_translation_success_observed",
        "github_star_prompt_eligible_launch_count",
    ):
        if stale_key in ui_data:
            del ui_data[stale_key]
            changed = True

    if "overlay_calibration" in data:
        del data["overlay_calibration"]
        changed = True

    managed_identity_data = data.get("managed_identity")
    if not isinstance(managed_identity_data, dict):
        managed_identity_data = {}
        data["managed_identity"] = managed_identity_data
        changed = True

    raw_installation_id = managed_identity_data.get("installation_id")
    normalized_installation_id = (
        raw_installation_id.strip() if isinstance(raw_installation_id, str) else ""
    )
    if raw_installation_id != normalized_installation_id:
        managed_identity_data["installation_id"] = normalized_installation_id
        changed = True

    raw_release_token = managed_identity_data.get("release_token")
    normalized_release_token = _parse_optional_str(raw_release_token)
    if raw_release_token != normalized_release_token:
        managed_identity_data["release_token"] = normalized_release_token
        changed = True

    raw_release_token_expires_at = managed_identity_data.get("release_token_expires_at")
    normalized_release_token_expires_at = _parse_optional_str(raw_release_token_expires_at)
    if raw_release_token_expires_at != normalized_release_token_expires_at:
        managed_identity_data["release_token_expires_at"] = normalized_release_token_expires_at
        changed = True

    raw_verified_hardware_hash = managed_identity_data.get("verified_hardware_hash")
    normalized_verified_hardware_hash = _parse_optional_str(raw_verified_hardware_hash)
    if (
        "verified_hardware_hash" not in managed_identity_data
        or raw_verified_hardware_hash != normalized_verified_hardware_hash
    ):
        managed_identity_data["verified_hardware_hash"] = normalized_verified_hardware_hash
        changed = True

    raw_verified_hardware_hash_salt_version = managed_identity_data.get(
        "verified_hardware_hash_salt_version"
    )
    normalized_verified_hardware_hash_salt_version = _parse_optional_int(
        raw_verified_hardware_hash_salt_version
    )
    if (
        "verified_hardware_hash_salt_version" not in managed_identity_data
        or raw_verified_hardware_hash_salt_version != normalized_verified_hardware_hash_salt_version
    ):
        managed_identity_data["verified_hardware_hash_salt_version"] = (
            normalized_verified_hardware_hash_salt_version
        )
        changed = True

    raw_active_managed_credential_ref = managed_identity_data.get("active_managed_credential_ref")
    normalized_active_managed_credential_ref = _parse_optional_str(
        raw_active_managed_credential_ref
    )
    if (
        "active_managed_credential_ref" not in managed_identity_data
        or raw_active_managed_credential_ref != normalized_active_managed_credential_ref
    ):
        managed_identity_data["active_managed_credential_ref"] = (
            normalized_active_managed_credential_ref
        )
        changed = True

    raw_active_managed_expires_at = managed_identity_data.get("active_managed_expires_at")
    normalized_active_managed_expires_at = _parse_optional_str(raw_active_managed_expires_at)
    if (
        "active_managed_expires_at" not in managed_identity_data
        or raw_active_managed_expires_at != normalized_active_managed_expires_at
    ):
        managed_identity_data["active_managed_expires_at"] = normalized_active_managed_expires_at
        changed = True

    raw_founder_letter_seen_credential_ref = managed_identity_data.get(
        "founder_letter_seen_credential_ref"
    )
    normalized_founder_letter_seen_credential_ref = _parse_optional_str(
        raw_founder_letter_seen_credential_ref
    )
    if (
        "founder_letter_seen_credential_ref" not in managed_identity_data
        or raw_founder_letter_seen_credential_ref != normalized_founder_letter_seen_credential_ref
    ):
        managed_identity_data["founder_letter_seen_credential_ref"] = (
            normalized_founder_letter_seen_credential_ref
        )
        changed = True

    raw_referral_id = managed_identity_data.get("referral_id")
    normalized_referral_id = normalize_owned_referral_id(raw_referral_id)
    if "referral_id" not in managed_identity_data or raw_referral_id != normalized_referral_id:
        managed_identity_data["referral_id"] = normalized_referral_id
        changed = True

    if "system_prompts" in data:
        data.pop("system_prompts", None)
        changed = True

    if data.get("settings_version") != version:
        data["settings_version"] = version
        changed = True

    return data, changed


def from_dict(data: dict[str, Any]) -> AppSettings:
    audio_data = data.get("audio") or {}
    desktop_audio_data = data.get("desktop_audio") or {}
    overlay_data = data.get("overlay") if isinstance(data.get("overlay"), dict) else {}
    legacy_overlay_calibration_data = (
        data.get("overlay_calibration") if isinstance(data.get("overlay_calibration"), dict) else {}
    )
    overlay_calibration_data = (
        overlay_data.get("calibration") if isinstance(overlay_data.get("calibration"), dict) else {}
    )
    merged_overlay_calibration_data = OverlayCalibration().to_dict()
    merged_overlay_calibration_data.update(legacy_overlay_calibration_data)
    merged_overlay_calibration_data.update(overlay_calibration_data)
    stt_data = data.get("stt") or {}
    ui_data = data.get("ui") or {}
    managed_identity_data = (
        data.get("managed_identity") if isinstance(data.get("managed_identity"), dict) else {}
    )
    peer_qwen_raw = (
        data.get("peer_qwen_asr_stt") if isinstance(data.get("peer_qwen_asr_stt"), dict) else {}
    )
    peer_soniox_data = (
        data.get("peer_soniox_stt") if isinstance(data.get("peer_soniox_stt"), dict) else {}
    )
    raw_provider_data = data.get("provider")
    provider_data = raw_provider_data if isinstance(raw_provider_data, dict) else {}
    if raw_provider_data is None:
        stt_provider_value = STTProviderName.LOCAL_QWEN.value
    elif isinstance(raw_provider_data, dict):
        stt_provider_value = provider_data.get("stt", STTProviderName.LOCAL_QWEN.value)
    else:
        stt_provider_value = STTProviderName.DEEPGRAM.value
    raw_peer_provider = (
        provider_data.get("peer_stt", STTProviderName.DEEPGRAM.value)
        if isinstance(raw_provider_data, dict)
        else STTProviderName.DEEPGRAM.value
    )

    input_host_api_raw = (
        audio_data["input_host_api"]
        if "input_host_api" in audio_data
        else WINDOWS_WASAPI_COMPATIBILITY_HOST_API
    )
    input_device_raw = audio_data.get("input_device")
    vad_threshold_raw = stt_data.get("vad_speech_threshold")
    legacy_system_prompt = str(data.get("system_prompt", ""))
    settings_version = _coerce_int(data.get("settings_version"), SETTINGS_SCHEMA_VERSION)
    parsed_custom_terms = _parse_custom_terms(stt_data.get("custom_terms", _default_custom_terms()))
    if "custom_vocabulary_enabled" in stt_data:
        custom_vocabulary_enabled = bool(stt_data.get("custom_vocabulary_enabled"))
    else:
        custom_vocabulary_enabled = any(bool(terms) for terms in parsed_custom_terms.values())

    qwen_raw = data.get("qwen") if isinstance(data.get("qwen"), dict) else {}
    deepseek_raw = data.get("deepseek") if isinstance(data.get("deepseek"), dict) else {}
    openai_raw = data.get("openai") if isinstance(data.get("openai"), dict) else {}
    local_llm_raw = data.get("local_llm") if isinstance(data.get("local_llm"), dict) else {}
    qwen_asr_raw = data.get("qwen_asr_stt") if isinstance(data.get("qwen_asr_stt"), dict) else {}
    openrouter_raw = data.get("openrouter") if isinstance(data.get("openrouter"), dict) else {}
    openrouter_model, openrouter_selected_source, openrouter_selection_alias = (
        _resolve_openrouter_main_selection(openrouter_raw, data)
    )
    qwen_settings = QwenSettings(
        region=_parse_qwen_region(
            qwen_raw.get("region"),
            legacy_asr_endpoint=qwen_asr_raw.get("endpoint"),
        ),
        llm_model=_parse_qwen_llm_model(qwen_raw.get("llm_model", QwenLLMModel.QWEN_35_PLUS.value)),
        workspace_endpoint=str(qwen_raw.get("workspace_endpoint", "") or ""),
    )

    settings = AppSettings(
        settings_version=settings_version,
        provider=ProviderSettings(
            stt=_parse_stt_provider(str(stt_provider_value)),
            peer_stt=_parse_peer_stt_provider(str(raw_peer_provider)),
            llm=_parse_llm_provider(provider_data.get("llm", LLMProviderName.GEMINI.value)),
        ),
        languages=LanguageSettings(
            source_language=data.get("languages", {}).get("source_language", "ko"),
            target_language=data.get("languages", {}).get("target_language", "en"),
            peer_source_language=str(data.get("languages", {}).get("peer_source_language", "")),
            # MIGRATION (r252): always clear the peer-target override. The
            # legacy default pinned it to "ko", the current UI
            # renders NO control for it, and a non-empty value silently forces
            # incoming voice into that language forever (a Chinese user's
            # incoming English translated to Korean and "nothing" could fix
            # it). Peer voice follows the user's own language ("Your
            # language") — the only behavior the UI actually shows.
            peer_target_language="",
            auto_detect_peer_voice=bool(
                data.get("languages", {}).get("auto_detect_peer_voice", False)),
            auto_detect_ignore_own=bool(
                data.get("languages", {}).get("auto_detect_ignore_own", False)),
            ignore_fillers=bool(
                data.get("languages", {}).get("ignore_fillers", True)),
            separate_target_language=str(
                data.get("languages", {}).get("separate_target_language", "")),
            recent_source_languages=list(
                dict.fromkeys(
                    list(data.get("languages", {}).get("recent_source_languages") or [])
                    + ["ko", "en", "zh-CN", "ja", "es", "fr"]
                )
            )[:6],
            recent_target_languages=list(
                dict.fromkeys(
                    list(data.get("languages", {}).get("recent_target_languages") or [])
                    + ["ko", "en", "zh-CN", "ja", "es", "fr"]
                )
            )[:6],
            active_preset=int(data.get("languages", {}).get("active_preset", 0)),
            presets=[
                LanguagePreset(
                    source_language=str(p.get("source_language", "en")),
                    target_languages=[str(t) for t in p.get("target_languages", ["zh-CN"])] or ["zh-CN"],
                    peer_source_language=str(p.get("peer_source_language", "")),
                    # legacy "ko" peer-target trap — see migration note above
                    # Cleared like the top-level field (see migration note):
                    # the preset restore re-pins this on every startup, which
                    # is how a legacy "ko" kept resurrecting after the v26
                    # migration cleared the field itself.
                    peer_target_language="",
                    extra_peer_sources=[str(c) for c in (p.get("extra_peer_sources") or [])],
                    extra_peer_targets=[str(c) for c in (p.get("extra_peer_targets") or [])],
                    stt_provider=str(p.get("stt_provider", "") or ""),
                    peer_stt_provider=str(p.get("peer_stt_provider", "") or ""),
                )
                for p in (data.get("languages", {}).get("presets") or [])
            ] or [
                LanguagePreset(source_language="en", target_languages=["zh-CN"]),
                LanguagePreset(source_language="en", target_languages=["ja"]),
                LanguagePreset(source_language="en", target_languages=["ko"]),
            ],
        ),
        audio=AudioSettings(
            internal_sample_rate_hz=_normalize_internal_sample_rate_hz(
                audio_data.get("internal_sample_rate_hz", STT_INTERNAL_SAMPLE_RATE_HZ)
            ),
            internal_channels=int(audio_data.get("internal_channels", 1)),
            ring_buffer_ms=int(audio_data.get("ring_buffer_ms", 500)),
            input_host_api=str(input_host_api_raw) if input_host_api_raw is not None else "",
            input_device=str(input_device_raw) if input_device_raw is not None else "",
        ),
        desktop_audio=DesktopAudioSettings(
            output_device=(
                str(desktop_audio_data.get("output_device"))
                if desktop_audio_data.get("output_device") is not None
                else ""
            ),
            vad_speech_threshold=float(desktop_audio_data.get("vad_speech_threshold", 0.6)),
            vad_hangover_ms=int(
                desktop_audio_data.get("vad_hangover_ms", DEFAULT_DESKTOP_AUDIO_VAD_HANGOVER_MS)
            ),
            vad_pre_roll_ms=int(desktop_audio_data.get("vad_pre_roll_ms", 500)),
            auto_gain=bool(desktop_audio_data.get("auto_gain", True)),
        ),
        overlay=OverlaySettings(
            target=_parse_overlay_target(overlay_data.get("target")),
            show_translation=bool(
                overlay_data.get("show_translation", ui_data.get("show_overlay_translation", True))
            ),
            show_peer_original=bool(
                overlay_data.get(
                    "show_peer_original", ui_data.get("show_overlay_peer_original", True)
                )
            ),
            show_self=bool(overlay_data.get("show_self", True)),
            single_turn_mode=bool(overlay_data.get("single_turn_mode", True)),
            peer_live_preview=bool(overlay_data.get("peer_live_preview", True)),
            show_romanization=bool(overlay_data.get("show_romanization", True)),
            # A native reader doesn't need the reading line for their OWN language
            # (a zh user knows the hanzi; the pinyin is noise) — so that one
            # defaults off, keyed on the UI locale. Other languages stay on.
            show_pinyin=bool(
                overlay_data.get("show_pinyin", _ui_locale_root(ui_data) != "zh")
            ),
            show_romaji=bool(
                overlay_data.get("show_romaji", _ui_locale_root(ui_data) != "ja")
            ),
            show_romaja=bool(
                overlay_data.get("show_romaja", _ui_locale_root(ui_data) != "ko")
            ),
            show_latin=bool(overlay_data.get("show_latin", True)),
            peer_original_follows_chatbox_format=bool(
                overlay_data.get("peer_original_follows_chatbox_format", True)
            ),
            calibration=OverlayCalibration(
                anchor=str(
                    merged_overlay_calibration_data.get(
                        "anchor",
                        OverlayCalibration().anchor,
                    )
                ),
                offset_x=float(
                    merged_overlay_calibration_data.get(
                        "offset_x",
                        OverlayCalibration().offset_x,
                    )
                ),
                offset_y=float(
                    merged_overlay_calibration_data.get(
                        "offset_y",
                        OverlayCalibration().offset_y,
                    )
                ),
                distance=float(
                    merged_overlay_calibration_data.get(
                        "distance",
                        OverlayCalibration().distance,
                    )
                ),
                text_scale=float(
                    merged_overlay_calibration_data.get(
                        "text_scale",
                        OverlayCalibration().text_scale,
                    )
                ),
                background_alpha=float(
                    merged_overlay_calibration_data.get(
                        "background_alpha",
                        OverlayCalibration().background_alpha,
                    )
                ),
            ),
            desktop_flet=_parse_desktop_flet_settings(overlay_data.get("desktop_flet")),
        ),
        stt=STTSettings(
            drain_timeout_s=float(stt_data.get("drain_timeout_s", 2.0)),
            mic_denoise=bool(stt_data.get("mic_denoise", False)),
            mic_auto_gain=bool(stt_data.get("mic_auto_gain", True)),
            speaker_id=bool(stt_data.get("speaker_id", True)),
            vad_speech_threshold=(lambda v: 0.35 if v >= 0.9 else v)(float(vad_threshold_raw)) if vad_threshold_raw is not None else 0.35,
            low_latency_mode=bool(stt_data.get("low_latency_mode", False)),
            low_latency_vad_hangover_ms=int(stt_data.get("low_latency_vad_hangover_ms", 600)),
            low_latency_merge_gap_ms=int(stt_data.get("low_latency_merge_gap_ms", 600)),
            low_latency_spec_retry_max=int(stt_data.get("low_latency_spec_retry_max", 10)),
            custom_vocabulary_enabled=custom_vocabulary_enabled,
            custom_terms=parsed_custom_terms,
        ),
        deepgram_stt=DeepgramSTTSettings(
            model=str(data.get("deepgram_stt", {}).get("model", "nova-3")),
        ),
        qwen_asr_stt=QwenASRSTTSettings(
            model=str(data.get("qwen_asr_stt", {}).get("model", "qwen3-asr-flash-realtime")),
            endpoint=qwen_settings.get_asr_endpoint(),
        ),
        soniox_stt=SonioxSTTSettings(
            model=str(data.get("soniox_stt", {}).get("model", "stt-rt-v6")),
            endpoint=str(
                data.get("soniox_stt", {}).get(
                    "endpoint", "wss://stt-rt.soniox.com/transcribe-websocket"
                )
            ),
            keepalive_interval_s=float(
                data.get("soniox_stt", {}).get("keepalive_interval_s", 10.0)
            ),
            trailing_silence_ms=int(data.get("soniox_stt", {}).get("trailing_silence_ms", 100)),
        ),
        whisper_stt=WhisperSTTSettings(
            model=str(data.get("whisper_stt", {}).get("model", "large-v3-turbo")),
            device=str(data.get("whisper_stt", {}).get("device", "cpu")),
        ),
        peer_qwen_asr_stt=PeerQwenASRSTTSettings(
            model=_parse_optional_str(peer_qwen_raw.get("model")),
            region=(
                QwenRegion(peer_qwen_raw["region"])
                if peer_qwen_raw.get("region") in {region.value for region in QwenRegion}
                else None
            ),
        ),
        peer_soniox_stt=PeerSonioxSTTSettings(
            model=_parse_optional_str(peer_soniox_data.get("model")),
            endpoint=_parse_optional_str(peer_soniox_data.get("endpoint")),
            keepalive_interval_s=_parse_optional_float(
                peer_soniox_data.get("keepalive_interval_s")
            ),
            trailing_silence_ms=_parse_optional_int(peer_soniox_data.get("trailing_silence_ms")),
        ),
        gemini=GeminiSettings(
            llm_model=_parse_gemini_llm_model(
                data.get("gemini", {}).get("llm_model", GeminiLLMModel.GEMINI_31_FLASH_LITE.value)
            ),
        ),
        openrouter=OpenRouterSettings(
            llm_model=openrouter_model,
            routing_mode=_parse_openrouter_routing_mode(
                openrouter_raw.get(
                    "routing_mode",
                    OpenRouterRoutingMode.LATENCY.value,
                )
            ),
            provider_routing=_parse_openrouter_provider_routing(
                openrouter_raw.get("provider_routing")
            ),
            selected_source=openrouter_selected_source,
            selection_alias=openrouter_selection_alias,
            fallback_selection_alias=_parse_openrouter_fallback_selection_alias(
                openrouter_raw.get("fallback_selection_alias")
            ),
            broker_base_url=_parse_openrouter_broker_base_url(
                openrouter_raw.get("broker_base_url")
            ),
        ),
        qwen=qwen_settings,
        deepseek=DeepSeekSettings(
            llm_model=_parse_deepseek_llm_model(
                deepseek_raw.get("llm_model", DeepSeekLLMModel.DEEPSEEK_V4_FLASH.value)
            ),
        ),
        openai=OpenAISettings(
            llm_model=_parse_openai_llm_model(
                openai_raw.get("llm_model", OpenAILLMModel.GPT_6_LUNA.value)
            ),
            weekly_budget_usd=_parse_weekly_budget(openai_raw.get("weekly_budget_usd", 0.0)),
        ),
        custom_stt=CustomSTTSettings(
            base_url=str(
                (data.get("custom_stt") or {}).get("base_url") or "http://127.0.0.1:8000/v1"
            ).strip(),
            model=str((data.get("custom_stt") or {}).get("model") or "whisper-1").strip(),
        ),
        local_llm=LocalLLMSettings(
            backend=_parse_local_llm_backend(local_llm_raw.get("backend")),
            base_url=_parse_local_llm_base_url(local_llm_raw.get("base_url")),
            model=_parse_local_llm_model(local_llm_raw.get("model")),
            extra_body=_parse_local_llm_extra_body(local_llm_raw.get("extra_body")),
        ),
        llm=LLMSettings(concurrency_limit=int(data.get("llm", {}).get("concurrency_limit", 5))),
        osc=OSCSettings(
            host=str(data.get("osc", {}).get("host", "127.0.0.1")),
            port=int(data.get("osc", {}).get("port", 9000)),
            chatbox_address=str(data.get("osc", {}).get("chatbox_address", "/chatbox/input")),
            chatbox_send=bool(data.get("osc", {}).get("chatbox_send", True)),
            chatbox_clear=bool(data.get("osc", {}).get("chatbox_clear", False)),
            chatbox_max_chars=int(data.get("osc", {}).get("chatbox_max_chars", 144)),
            vrc_mic_intercept=bool(data.get("osc", {}).get("vrc_mic_intercept", True)),
            chatbox_include_source=bool(data.get("osc", {}).get("chatbox_include_source", False)),
            chatbox_live_preview=bool(data.get("osc", {}).get("chatbox_live_preview", True)),
            avatar_controls=bool(data.get("osc", {}).get("avatar_controls", True)),
        ),
        secrets=SecretsSettings(
            backend=SecretsBackend(
                data.get("secrets", {}).get("backend", SecretsBackend.KEYRING.value)
            ),
            encrypted_file_path=data.get("secrets", {}).get("encrypted_file_path", "secrets.json"),
        ),
        ui=UiSettings(
            locale=str(ui_data.get("locale", "en")),
            # Restored from the saved value so the toggles persist across launches.
            overlay_enabled=bool(ui_data.get("overlay_enabled", False)),
            peer_translation_enabled=bool(ui_data.get("peer_translation_enabled", False)),
            peer_translation_eula_accepted=bool(
                ui_data.get("peer_translation_eula_accepted", False)
            ),
            integrated_context_enabled=bool(ui_data.get("integrated_context_enabled", True)),
            integrated_context_bootstrapped=bool(
                ui_data.get("integrated_context_bootstrapped", False)
            ),
            show_pinyin=bool(ui_data.get("show_pinyin", False)),
            show_romaji=bool(ui_data.get("show_romaji", False)),
            send_pinyin=bool(ui_data.get("send_pinyin", False)),
            send_romaji=bool(ui_data.get("send_romaji", False)),
            show_latin=bool(ui_data.get("show_latin", False)),
            send_latin=bool(ui_data.get("send_latin", False)),
            pinyin_word_grouping=bool(ui_data.get("pinyin_word_grouping", True)),
            chatbox_reading_only=bool(ui_data.get("chatbox_reading_only", False)),
            autolaunch_with_steamvr=bool(ui_data.get("autolaunch_with_steamvr", False)),
            auto_download_updates=bool(ui_data.get("auto_download_updates", True)),
            last_run_build=int(ui_data.get("last_run_build", 0) or 0),
            show_boot_splash=bool(ui_data.get("show_boot_splash", True)),
            boot_splash_opacity=max(
                20, min(100, int(ui_data.get("boot_splash_opacity", 85) or 85))
            ),
            show_update_notes_on_launch=bool(
                ui_data.get("show_update_notes_on_launch", True)
            ),
            self_in_overlay=bool(ui_data.get("self_in_overlay", True)),
            typed_in_overlay=bool(ui_data.get("typed_in_overlay", True)),
            filter_peer_by_target_languages=bool(ui_data.get("filter_peer_by_target_languages", False)),
            unified_translation_ui=bool(ui_data.get("unified_translation_ui", True)),
        chat_log_format=str(ui_data.get("chat_log_format", "orig_read_trans")),
        chat_show_pinyin=bool(
            ui_data.get("chat_show_pinyin", _ui_locale_root(ui_data) != "zh")
        ),
        chat_show_romaji=bool(
            ui_data.get("chat_show_romaji", _ui_locale_root(ui_data) != "ja")
        ),
        chat_show_romaja=bool(
            ui_data.get("chat_show_romaja", _ui_locale_root(ui_data) != "ko")
        ),
        chat_show_latin=bool(ui_data.get("chat_show_latin", True)),
        log_api_request_content=bool(ui_data.get("log_api_request_content", False)),
        ptt_mute_sync=bool(ui_data.get("ptt_mute_sync", False)),
            show_pending_echo=bool(ui_data.get("show_pending_echo", True)),
            chatbox_send_peer=bool(ui_data.get("chatbox_send_peer", False)),
            chatbox_send_peer_translation_only=bool(
                ui_data.get("chatbox_send_peer_translation_only", False)
            ),
            loopback_selected_languages_only=bool(ui_data.get("loopback_selected_languages_only", False)),
            window_width=int(ui_data.get("window_width") or 0),
            window_height=int(ui_data.get("window_height") or 0),
        ),
        api_key_verified=ApiKeyVerificationSettings(
            deepgram=bool(data.get("api_key_verified", {}).get("deepgram", False)),
            soniox=bool(data.get("api_key_verified", {}).get("soniox", False)),
            google=bool(data.get("api_key_verified", {}).get("google", False)),
            openrouter=bool(data.get("api_key_verified", {}).get("openrouter", False)),
            deepseek=bool(data.get("api_key_verified", {}).get("deepseek", False)),
            openai=bool(data.get("api_key_verified", {}).get("openai", False)),
            elevenlabs=bool(data.get("api_key_verified", {}).get("elevenlabs", False)),
            alibaba_beijing=bool(data.get("api_key_verified", {}).get("alibaba_beijing", False)),
            alibaba_singapore=bool(
                data.get("api_key_verified", {}).get("alibaba_singapore", False)
            ),
            deepl=bool(data.get("api_key_verified", {}).get("deepl", False)),
        ),
        managed_identity=ManagedIdentitySettings(
            installation_id=_parse_optional_str(managed_identity_data.get("installation_id")) or "",
            release_token=_parse_optional_str(managed_identity_data.get("release_token")),
            release_token_expires_at=_parse_optional_str(
                managed_identity_data.get("release_token_expires_at")
            ),
            verified_hardware_hash=_parse_optional_str(
                managed_identity_data.get("verified_hardware_hash")
            ),
            verified_hardware_hash_salt_version=_parse_optional_int(
                managed_identity_data.get("verified_hardware_hash_salt_version")
            ),
            active_managed_credential_ref=_parse_optional_str(
                managed_identity_data.get("active_managed_credential_ref")
            ),
            active_managed_expires_at=_parse_optional_str(
                managed_identity_data.get("active_managed_expires_at")
            ),
            founder_letter_seen_credential_ref=_parse_optional_str(
                managed_identity_data.get("founder_letter_seen_credential_ref")
            ),
            referral_id=normalize_owned_referral_id(managed_identity_data.get("referral_id")),
        ),
        system_prompt=legacy_system_prompt,
        system_prompts={},
    )

    translation_data = data.get("translation") if isinstance(data.get("translation"), dict) else {}
    translation_history = _parse_translation_connection_history(
        translation_data.get("connection_history") if isinstance(translation_data, dict) else None
    )
    if _translation_data_has_valid_model(translation_data):
        settings.translation = _normalize_translation_settings(
            model=_parse_translation_model(translation_data.get("model")),
            connection=_parse_translation_connection(translation_data.get("connection")),
            history=translation_history,
        )
    else:
        settings.translation = _derive_translation_settings_from_runtime(
            settings,
            history=translation_history,
        )
    materialize_translation_settings(settings)

    ensure_prompt_defaults(settings)
    settings.validate()
    return settings


def _reconcile_self_in_overlay(settings: "AppSettings") -> None:
    """r334: ui.self_in_overlay (hub gate) and overlay.show_self (presenter
    gate) were two switches for ONE user-visible behaviour — "do my own
    messages appear in the overlay" — surfaced as separate cards in General
    and Overlay. Effective behaviour was the AND of both, so migrate to that
    value and keep them locked together from here on.
    """
    merged = bool(settings.ui.self_in_overlay) and bool(settings.overlay.show_self)
    settings.ui.self_in_overlay = merged
    settings.overlay.show_self = merged


def _seed_preset_model_pins(settings: AppSettings) -> None:
    """Every favorites tab carries an explicit model pin. Tabs from older
    configs (pin == "") adopt the CURRENT global provider once, so switching
    tabs always restores that tab's own model instead of trailing whatever
    was picked last on another tab."""
    for preset in settings.languages.presets:
        if not preset.stt_provider:
            preset.stt_provider = settings.provider.stt.value
        if not preset.peer_stt_provider:
            preset.peer_stt_provider = settings.provider.peer_stt.value


def load_settings(path: Path) -> AppSettings:
    raw = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError("settings file must contain a JSON object")
    migrated, changed = _migrate_settings_dict(raw)
    settings = from_dict(migrated)
    if changed:
        save_settings(path, settings)
    _reconcile_self_in_overlay(settings)
    _seed_preset_model_pins(settings)
    return settings


def save_settings(path: Path, settings: AppSettings) -> None:
    settings.validate()
    path.parent.mkdir(parents=True, exist_ok=True)
    _atomic_write_text(
        path,
        json.dumps(to_dict(settings), ensure_ascii=False, indent=2),
        encoding="utf-8",
    )


def _atomic_write_text(path: Path, content: str, *, encoding: str) -> None:
    tmp_path = path.with_suffix(path.suffix + ".tmp")
    try:
        tmp_path.write_text(content, encoding=encoding)
        tmp_path.replace(path)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except Exception:
            pass
        raise
