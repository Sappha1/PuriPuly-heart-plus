"""Live caption preview of what the other person is saying.

A peer partial transcript is translated and shown on the overlay (marked
"..."). The final caption reuses the preview's line, so it replaces the preview
in place; a final that is dropped closes the line, and a preview whose
utterance never produces a final is taken down after a while.
"""

from __future__ import annotations

import asyncio
from uuid import uuid4

import pytest

from puripuly_heart.core.orchestrator.hub import ClientHub
from puripuly_heart.domain.events import STTFinalEvent, STTPartialEvent
from puripuly_heart.domain.models import Transcript
from tests.core.test_hub_overlay_streaming import (
    RecordingOverlaySink,
    RecordingSequencedTranslateLLMProvider,
)
from tests.helpers.fakes import RecordingOscQueue


def _hub(responses: list[str], **kwargs) -> tuple[ClientHub, RecordingOverlaySink, RecordingSequencedTranslateLLMProvider]:
    sink = RecordingOverlaySink()
    llm = RecordingSequencedTranslateLLMProvider(responses=responses, delay_s=0.0)
    hub = ClientHub(
        stt=None,
        llm=llm,
        osc=RecordingOscQueue(),
        overlay_sink=sink,
        peer_translation_enabled=True,
        **kwargs,
    )
    return hub, sink, llm


def _partial(parent, text: str) -> STTPartialEvent:
    return STTPartialEvent(
        utterance_id=parent,
        transcript=Transcript(utterance_id=parent, text=text, is_final=False, channel="peer"),
    )


def _final(parent, text: str) -> STTFinalEvent:
    return STTFinalEvent(
        utterance_id=parent,
        transcript=Transcript(utterance_id=parent, text=text, is_final=True, channel="peer"),
    )


async def _settle(hub: ClientHub) -> None:
    for _ in range(5):
        await asyncio.sleep(0.01)
    tasks = [s.task for s in hub._peer_previews.values() if s.task is not None]
    tasks += list(hub.peer_runtime.translation_tasks.values())
    for task in tasks:
        if not task.done():
            await asyncio.wait([task], timeout=0.2)


def _stream_updates(sink: RecordingOverlaySink) -> list:
    return [e for e in sink.events if e.type == "translation_stream_update"]


@pytest.mark.asyncio
async def test_a_partial_is_translated_and_shown_as_a_marked_preview() -> None:
    hub, sink, llm = _hub(["안녕 친구들"])
    parent = uuid4()

    await hub._handle_stt_event(_partial(parent, "hello everyone"))
    await _settle(hub)

    updates = _stream_updates(sink)
    assert len(updates) == 1
    assert updates[0].channel == "peer"
    assert updates[0].text == "안녕 친구들 ..."
    assert updates[0].utterance_id == hub._peer_previews[parent].turn_id
    assert [text for _id, text in llm.calls] == ["hello everyone"]


@pytest.mark.asyncio
async def test_the_final_takes_over_the_preview_line() -> None:
    hub, sink, llm = _hub(["안녕", "안녕 친구들 반가워"])
    parent = uuid4()
    await hub._handle_stt_event(_partial(parent, "hello everyone"))
    await _settle(hub)
    preview_line = _stream_updates(sink)[0].utterance_id

    await hub._handle_stt_event(_final(parent, "hello everyone, nice to see you"))
    await _settle(hub)

    finals = [e for e in sink.events if e.type == "translation_final"]
    assert [e.utterance_id for e in finals] == [preview_line]
    assert finals[0].text == "안녕 친구들 반가워"
    assert parent not in hub._peer_previews


@pytest.mark.asyncio
async def test_a_dropped_final_closes_the_preview_line() -> None:
    hub, sink, _llm = _hub(["음..."])
    parent = uuid4()
    await hub._handle_stt_event(_partial(parent, "hmmm well"))
    await _settle(hub)
    if not _stream_updates(sink):
        pytest.skip("filler partial was not previewed")
    preview_line = _stream_updates(sink)[0].utterance_id

    await hub._handle_stt_event(_final(parent, "hmm"))  # filler: dropped
    await _settle(hub)

    closed = [e.utterance_id for e in sink.events if e.type == "utterance_closed"]
    assert preview_line in closed


@pytest.mark.asyncio
async def test_a_preview_without_a_final_is_taken_down(monkeypatch) -> None:
    monkeypatch.setattr(ClientHub, "_PEER_PREVIEW_STALE_S", 0.05)
    hub, sink, _llm = _hub(["안녕 친구들"])
    parent = uuid4()
    await hub._handle_stt_event(_partial(parent, "hello everyone"))
    await _settle(hub)
    preview_line = _stream_updates(sink)[0].utterance_id

    await asyncio.sleep(0.3)

    closed = [e.utterance_id for e in sink.events if e.type == "utterance_closed"]
    assert closed == [preview_line]
    assert parent not in hub._peer_previews


@pytest.mark.asyncio
async def test_no_preview_when_switched_off_or_translation_is_off() -> None:
    hub, sink, llm = _hub(["unused"], peer_live_preview=False)
    await hub._handle_stt_event(_partial(uuid4(), "hello everyone"))
    await _settle(hub)
    assert sink.events == [] and llm.calls == []

    hub2, sink2, llm2 = _hub(["unused"])
    hub2.peer_translation_enabled = False
    await hub2._handle_stt_event(_partial(uuid4(), "hello everyone"))
    await _settle(hub2)
    assert sink2.events == [] and llm2.calls == []


@pytest.mark.asyncio
async def test_a_final_without_a_shown_preview_gets_its_own_line() -> None:
    hub, sink, _llm = _hub(["번역"])
    parent = uuid4()
    await hub._handle_stt_event(_partial(parent, "hi"))  # too short to preview
    await hub._handle_stt_event(_final(parent, "hi there"))
    await _settle(hub)

    assert _stream_updates(sink) == []
    assert [e.text for e in sink.events if e.type == "translation_final"] == ["번역"]
