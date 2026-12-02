"""TALK/LISTEN rows show whether speech recognition is starting or failed.

"Preparing..." while a session connects, "Recognition unavailable" when it
could not start or failed, and the model name once it runs. The input card's
connection line follows TALK only.
"""

from __future__ import annotations

import asyncio

import pytest

pytest.importorskip("flet")

from puripuly_heart.domain.events import STTSessionState, UIEvent, UIEventType
from puripuly_heart.ui.event_bridge import UIEventBridge
from tests.ui.test_event_bridge import DummyApp, DummyDashboard


class StatusDashboard(DummyDashboard):
    def __init__(self) -> None:
        super().__init__()
        self.recognition: list[tuple[str, str]] = []

    def set_recognition_status(self, channel: str, status: str) -> None:
        self.recognition.append((channel, status))

    def show_translation_error(self, text: str, *, channel=None) -> None:
        pass


def _bridge() -> tuple[UIEventBridge, StatusDashboard]:
    app = DummyApp()
    app.view_dashboard = StatusDashboard()
    return UIEventBridge(app=app, event_queue=asyncio.Queue()), app.view_dashboard


def _state(state: STTSessionState, channel: str) -> UIEvent:
    return UIEvent(type=UIEventType.SESSION_STATE_CHANGED, payload=state, channel=channel)


@pytest.mark.asyncio
async def test_rows_say_preparing_then_clear_once_running() -> None:
    bridge, dash = _bridge()
    await bridge._handle_event(_state(STTSessionState.CONNECTING, "peer"))
    await bridge._handle_event(_state(STTSessionState.STREAMING, "peer"))

    assert dash.recognition == [("peer", "preparing"), ("peer", "")]


@pytest.mark.asyncio
async def test_a_failed_start_says_unavailable_until_the_next_start() -> None:
    bridge, dash = _bridge()
    await bridge._handle_event(_state(STTSessionState.CONNECTING, "self"))
    await bridge._handle_event(_state(STTSessionState.DISCONNECTED, "self"))
    await bridge._handle_event(UIEvent(
        type=UIEventType.ERROR,
        payload="Failed to open STT session after 3 attempts: refused",
        source="Mic",
        channel="self",
        runtime_log_handled=True,
    ))
    assert dash.recognition[-1] == ("self", "unavailable")

    await bridge._handle_event(_state(STTSessionState.CONNECTING, "self"))
    await bridge._handle_event(_state(STTSessionState.STREAMING, "self"))
    assert dash.recognition[-1] == ("self", "")


@pytest.mark.asyncio
async def test_translation_errors_do_not_mark_recognition_unavailable() -> None:
    from uuid import uuid4

    bridge, dash = _bridge()
    await bridge._handle_event(UIEvent(
        type=UIEventType.ERROR,
        payload="OpenAI request failed (status=429)",
        utterance_id=uuid4(),
        source="Peer",
        channel="peer",
    ))
    assert dash.recognition == []


@pytest.mark.asyncio
async def test_the_input_card_status_follows_talk_only() -> None:
    bridge, dash = _bridge()
    await bridge._handle_event(_state(STTSessionState.CONNECTING, "peer"))
    await bridge._handle_event(_state(STTSessionState.STREAMING, "self"))
    assert dash.statuses == ["connected"]
