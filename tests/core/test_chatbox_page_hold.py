"""Chatbox pages stay readable and delivery survives a failed send.

A live preview waits a full page interval after the last finished page, so the
end of a message is not replaced the moment you start talking again. A send
that fails with something other than an OSError is reported and skipped; it
must not end chatbox delivery for the rest of the session.
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from uuid import uuid4

from puripuly_heart.core.clock import FakeClock
from puripuly_heart.core.orchestrator.hub import ClientHub
from puripuly_heart.core.osc.chatbox_paginator import ChatboxPaginator
from puripuly_heart.domain.models import OSCMessage


@dataclass
class RecordingSender:
    sent: list[str] = field(default_factory=list)
    fail_next: Exception | None = None

    def send_chatbox(self, text: str) -> None:
        if self.fail_next is not None:
            exc, self.fail_next = self.fail_next, None
            raise exc
        self.sent.append(text)

    def send_typing(self, is_typing: bool) -> None:
        if self.fail_next is not None:
            exc, self.fail_next = self.fail_next, None
            raise exc


def _paginator(clock: FakeClock) -> tuple[ChatboxPaginator, RecordingSender]:
    sender = RecordingSender()
    return ChatboxPaginator(sender=sender, clock=clock, max_chars=20, page_interval_s=3.0), sender


def test_the_last_page_of_a_long_message_is_not_replaced_by_a_preview() -> None:
    clock = FakeClock()
    pag, sender = _paginator(clock)
    pag.enqueue(OSCMessage(uuid4(), "a" * 30, created_at=0.0))  # 2 pages

    clock.advance(3.0)
    pag.process_due()  # the last page goes out now
    assert sender.sent == ["a" * 20, "a" * 10]

    clock.advance(0.1)  # you start talking again right away
    assert pag.send_preview("next thing") is False
    clock.advance(2.8)
    assert pag.send_preview("next thing") is False

    clock.advance(0.2)  # a full page interval after the last page
    assert pag.send_preview("next thing") is True
    assert sender.sent[-1] == "next thing"


def test_a_short_finished_message_also_stays_up_for_one_interval() -> None:
    clock = FakeClock()
    pag, sender = _paginator(clock)
    pag.enqueue(OSCMessage(uuid4(), "hello there", created_at=0.0))

    clock.advance(1.0)
    assert pag.send_preview("again") is False
    clock.advance(2.0)
    assert pag.send_preview("again") is True


def test_previews_do_not_hold_back_other_previews() -> None:
    clock = FakeClock()
    pag, sender = _paginator(clock)
    assert pag.send_preview("one") is True
    clock.advance(0.5)
    assert pag.send_preview("one two") is True
    assert sender.sent == ["one", "one two"]


def test_a_non_oserror_send_failure_is_skipped_and_delivery_continues() -> None:
    clock = FakeClock()
    pag, sender = _paginator(clock)
    sender.fail_next = ValueError("bad payload")

    pag.enqueue(OSCMessage(uuid4(), "first", created_at=0.0))  # fails, reported
    pag.enqueue(OSCMessage(uuid4(), "second", created_at=0.0))
    assert sender.sent == ["second"]

    sender.fail_next = RuntimeError("typing failed")
    pag.send_typing(True)  # must not raise


@dataclass
class _FlakyOsc:
    calls: int = 0

    def process_due(self) -> None:
        self.calls += 1
        if self.calls == 1:
            raise RuntimeError("one bad page")


def test_the_flush_loop_keeps_running_after_an_error() -> None:
    osc = _FlakyOsc()
    hub = ClientHub(
        stt=None,
        llm=None,
        osc=osc,
        clock=FakeClock(),
        source_language="en",
        target_language="ko",
    )

    async def main() -> None:
        task = asyncio.create_task(hub._run_osc_flush_loop())
        await asyncio.sleep(0.35)
        assert not task.done()
        task.cancel()

    asyncio.run(main())
    assert osc.calls >= 3
