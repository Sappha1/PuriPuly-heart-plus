"""Second launch brings the running window forward, or says the app is running."""

from __future__ import annotations

from puripuly_heart.ui import running_instance as ri


class _User32:
    def __init__(self, *, window=0, visible=False, iconic=False, focus_ok=True):
        self.window, self.visible, self.iconic, self.focus_ok = window, visible, iconic, focus_ok
        self.calls: list = []

    def FindWindowW(self, cls, title):
        self.calls.append(("find", title))
        return self.window

    def IsWindowVisible(self, window):
        return self.visible

    def IsIconic(self, window):
        return self.iconic

    def ShowWindow(self, window, cmd):
        self.calls.append(("show", cmd))
        return 1

    def SetForegroundWindow(self, window):
        self.calls.append(("focus", window))
        return self.focus_ok

    def MessageBoxW(self, owner, text, title, flags):
        self.calls.append(("notice", title))
        return 1


def test_a_visible_window_is_brought_forward(monkeypatch):
    monkeypatch.setattr(ri, "_texts", lambda: ("PuriPulyHeart+", "running"))
    user32 = _User32(window=42, visible=True)
    assert ri.notify_running_instance(user32) == "focused"
    assert ("focus", 42) in user32.calls
    assert not any(c[0] == "notice" for c in user32.calls)


def test_a_minimized_window_is_restored_first(monkeypatch):
    monkeypatch.setattr(ri, "_texts", lambda: ("PuriPulyHeart+", "running"))
    user32 = _User32(window=42, visible=True, iconic=True)
    assert ri.notify_running_instance(user32) == "focused"
    assert user32.calls.index(("show", ri._SW_RESTORE)) < user32.calls.index(("focus", 42))


def test_no_window_or_refused_focus_shows_the_notice(monkeypatch):
    monkeypatch.setattr(ri, "_texts", lambda: ("PuriPulyHeart+", "running"))
    missing = _User32(window=0)
    assert ri.notify_running_instance(missing) == "notified"
    refused = _User32(window=42, visible=True, focus_ok=False)
    assert ri.notify_running_instance(refused) == "notified"
    assert ("notice", "PuriPulyHeart+") in refused.calls


def test_the_notice_text_exists_in_every_language():
    from puripuly_heart.ui.i18n import t_for_locale

    for locale in ("en", "zh-CN", "ja", "ko", "ru"):
        text = t_for_locale(locale, "app.already_running")
        assert text != "app.already_running" and "PuriPulyHeart+" in text
