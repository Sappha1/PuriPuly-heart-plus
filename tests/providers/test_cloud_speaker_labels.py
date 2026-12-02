"""Cloud speech recognition: Soniox v6 partials and speaker separation, Scribe
v3 speaker separation, and how a recognizer's speaker label reaches captions."""

from __future__ import annotations

import asyncio
import json
import sys
from types import SimpleNamespace
from uuid import uuid4

import pytest

from puripuly_heart.config.settings import AppSettings, load_settings, save_settings
from puripuly_heart.core.overlay.sink import OverlayEventAdapter
from puripuly_heart.domain.models import Transcript
from puripuly_heart.providers.stt import elevenlabs_scribe as scribe
from puripuly_heart.providers.stt import soniox
from tests.providers.test_scribe_and_custom_stt import _WS


def _soniox(*, diarize: bool = False) -> soniox._SonioxSession:
    return soniox._SonioxSession(
        api_key="k",
        model=soniox.SONIOX_DEFAULT_MODEL,
        endpoint="wss://example",
        sample_rate_hz=16000,
        language_hints=["en"],
        context_terms=[],
        keepalive_interval_s=10.0,
        trailing_silence_ms=100,
        connect_timeout_s=5.0,
        enable_speaker_diarization=diarize,
    )


def _events(session) -> list:
    out = []
    while not session._events.empty():
        out.append(session._events.get_nowait())
    return out


def test_soniox_defaults_to_the_v6_model_and_old_defaults_move_up(tmp_path) -> None:
    assert soniox.SonioxRealtimeSTTBackend(api_key="k", language_hints=[]).model == "stt-rt-v6"
    assert AppSettings().soniox_stt.model == "stt-rt-v6"

    for old in ("stt-rt-v3", "stt-rt-v4", "stt-rt-v5"):
        settings = AppSettings()
        settings.soniox_stt.model = old
        path = tmp_path / f"{old}.json"
        save_settings(path, settings)
        data = json.loads(path.read_text(encoding="utf-8"))
        data["soniox_stt"]["model"] = old
        path.write_text(json.dumps(data), encoding="utf-8")
        assert load_settings(path).soniox_stt.model == "stt-rt-v6"


def test_soniox_streams_what_has_been_heard_as_partials(monkeypatch) -> None:
    session = _soniox()
    clock = [100.0]
    monkeypatch.setattr(soniox.time, "monotonic", lambda: clock[0])

    session._handle_message(json.dumps({"tokens": [
        {"text": "Hello", "is_final": True, "end_ms": 300},
        {"text": " wor", "is_final": False},
    ]}))
    clock[0] += 0.1  # inside the throttle window: no new partial
    session._handle_message(json.dumps({"tokens": [{"text": " world", "is_final": False}]}))
    clock[0] += 0.3
    session._handle_message(json.dumps({"tokens": [{"text": " world!", "is_final": False}]}))

    partials = [(e.text, e.is_final) for e in _events(session)]
    assert partials == [("Hello wor", False), ("Hello world!", False)]


def test_soniox_labels_a_final_with_the_speaker_who_said_most_of_it() -> None:
    session = _soniox(diarize=True)
    session._handle_message(json.dumps({"tokens": [
        {"text": "Hi", "is_final": True, "end_ms": 100, "speaker": "1"},
        {"text": " there, how are you", "is_final": True, "end_ms": 900, "speaker": "2"},
        {"text": "<fin>", "is_final": True},
    ]}))
    finals = [e for e in _events(session) if e.is_final]
    assert len(finals) == 1
    assert finals[0].speaker_label.endswith(":2")
    assert finals[0].speaker_label.startswith(session._speaker_scope)


def test_soniox_without_separation_sends_no_label_and_no_request_flag() -> None:
    session = _soniox(diarize=False)
    session._handle_message(json.dumps({"tokens": [
        {"text": "Hi there", "is_final": True, "end_ms": 100, "speaker": "1"},
        {"text": "<fin>", "is_final": True},
    ]}))
    finals = [e for e in _events(session) if e.is_final]
    assert finals[0].speaker_label == ""


@pytest.fixture
def scribe_ws(monkeypatch):
    holder: dict = {}

    async def connect(url, **kwargs):
        holder.update(url=url, kwargs=kwargs, ws=_WS())
        return holder["ws"]

    monkeypatch.setitem(sys.modules, "websockets", SimpleNamespace(connect=connect))
    return holder


async def _next(session, timeout=1.0):
    return await asyncio.wait_for(session._events.get(), timeout)


def test_scribe_uses_v3_and_asks_for_speakers_only_when_told() -> None:
    assert scribe.SCRIBE_MODEL == "scribe_v3_live"
    assert "model_id=scribe_v3_live" in scribe.scribe_url()
    assert "diarize" not in scribe.scribe_url()
    url = scribe.scribe_url(diarize=True)
    assert "diarize=true" in url and "include_timestamps=true" in url


@pytest.mark.asyncio
async def test_scribe_final_waits_for_its_speaker_words(scribe_ws) -> None:
    session = await scribe.ElevenLabsScribeSTTBackend(api_key="k", diarize=True).open_session()
    ws = scribe_ws["ws"]
    try:
        await session.on_speech_end()
        await asyncio.sleep(0.05)
        ws.push({"message_type": "committed_transcript", "segment_index": 0,
                 "text": "hello there friend"})
        await asyncio.sleep(0.05)
        assert session._events.empty()  # held for the speaker words
        ws.push({"message_type": "diarized_transcript", "segment_index": 0,
                 "text": "hello there friend",
                 "words": [{"text": "hello ", "speaker_id": "A"},
                           {"text": "there friend", "speaker_id": "B"}]})
        final = await _next(session)
        assert (final.text, final.is_final) == ("hello there friend", True)
        assert final.speaker_label.endswith(":B")
    finally:
        await session.close()


@pytest.mark.asyncio
async def test_scribe_final_goes_out_without_a_label_when_words_are_late(
    scribe_ws, monkeypatch
) -> None:
    monkeypatch.setattr(scribe, "_DIARIZE_WAIT_S", 0.05)
    session = await scribe.ElevenLabsScribeSTTBackend(api_key="k", diarize=True).open_session()
    ws = scribe_ws["ws"]
    try:
        await session.on_speech_end()
        await asyncio.sleep(0.05)
        ws.push({"message_type": "committed_transcript", "segment_index": 0, "text": "hi"})
        final = await _next(session)
        assert (final.text, final.speaker_label) == ("hi", "")
    finally:
        await session.close()


@pytest.mark.asyncio
async def test_scribe_merged_speakers_label_as_the_survivor(scribe_ws) -> None:
    session = await scribe.ElevenLabsScribeSTTBackend(api_key="k", diarize=True).open_session()
    ws = scribe_ws["ws"]
    try:
        ws.push({"message_type": "speakers_merged", "from_speaker_id": "C", "to_speaker_id": "A"})
        await session.on_speech_end()
        await asyncio.sleep(0.05)
        ws.push({"message_type": "committed_transcript", "segment_index": 3, "text": "ok"})
        ws.push({"message_type": "diarized_transcript", "segment_index": 3, "text": "ok",
                 "words": [{"text": "ok", "speaker_id": "C"}]})
        final = await _next(session)
        assert final.speaker_label.endswith(":A")
    finally:
        await session.close()


@pytest.mark.asyncio
async def test_scribe_talk_channel_is_unchanged(scribe_ws) -> None:
    session = await scribe.ElevenLabsScribeSTTBackend(api_key="k").open_session()
    ws = scribe_ws["ws"]
    try:
        await session.on_speech_end()
        await asyncio.sleep(0.05)
        ws.push({"message_type": "committed_transcript", "segment_index": 0, "text": "hello"})
        final = await _next(session)
        assert (final.text, final.speaker_label) == ("hello", "")
    finally:
        await session.close()


def test_a_recognizer_speaker_gets_its_own_overlay_color_slot() -> None:
    adapter = OverlayEventAdapter()

    def line(label: str) -> Transcript:
        return Transcript(uuid4(), "x", True, channel="peer", speaker_label=label)

    first = adapter.speaker_index_for(line("s:1"))
    second = adapter.speaker_index_for(line("s:2"))
    assert first is not None and second is not None and first != second
    assert adapter.speaker_index_for(line("s:1")) == first
    assert adapter.speaker_index_for(line("")) is None
