"""'Translate while they talk' shows a greyed, inert Off when the LISTEN speech
model only reports finished lines; the (i) / hover note says why - in
Settings > Overlay and in the overlay button's right-click menu."""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import flet as ft
import pytest

from puripuly_heart.config.settings import (
    AppSettings,
    STTProviderName,
    peer_live_preview_supported,
)
from puripuly_heart.ui.i18n import t
from puripuly_heart.ui.views import settings as settings_view
from puripuly_heart.ui.views.dashboard import DashboardView

OFF = t("settings.option.off")
LABEL = t("dashboard.overlay.peer_preview")


def test_only_models_that_stream_unfinished_text_support_it() -> None:
    supported = {p.value for p in STTProviderName if peer_live_preview_supported(p)}
    assert supported == {"gemini_transcribe", "soniox", "elevenlabs_scribe"}


def _walk(control):
    yield control
    for attr in ("content", "controls"):
        value = getattr(control, attr, None)
        if isinstance(value, list):
            for item in value:
                yield from _walk(item)
        elif isinstance(value, ft.Control):
            yield from _walk(value)


def _menu_row(provider: str) -> ft.Container:
    dash = DashboardView()
    dash._current_peer_stt_provider_value = provider
    dash._overlay_peer_live_preview = True
    captured: dict = {}

    def _popover(x, y, content, **kw):
        captured["content"] = content
        return lambda: None

    dash._open_popover_at = _popover
    dash._on_overlay_right_click(SimpleNamespace(global_y=100, local_y=100))
    for node in _walk(captured["content"]):
        if isinstance(node, ft.Container) and isinstance(node.content, ft.Row):
            if any(getattr(c, "value", None) == LABEL for c in node.content.controls):
                return node
    raise AssertionError("row not found")


@pytest.mark.parametrize("provider", ["whisper", "local_qwen", "deepgram"])
def test_the_overlay_menu_shows_a_greyed_inert_off(provider) -> None:
    row = _menu_row(provider)
    pill = row.content.controls[-1]
    assert pill.on_click is None
    assert [n.value for n in _walk(pill) if isinstance(n, ft.Text)] == [OFF]
    notes = [n.tooltip for n in _walk(row) if getattr(n, "tooltip", None)]
    assert any("Gemini Transcribe" in note for note in notes)


@pytest.mark.parametrize("provider", ["soniox", "gemini_transcribe"])
def test_the_overlay_menu_offers_a_working_toggle(provider) -> None:
    row = _menu_row(provider)
    pill = row.content.controls[-1]
    assert callable(pill.on_click)
    notes = [n.tooltip for n in _walk(row) if getattr(n, "tooltip", None)]
    assert not any("Gemini Transcribe" in note for note in notes)


class _Secrets:
    def get(self, _key: str) -> str | None:
        return None


def _settings_view(monkeypatch, peer_stt: STTProviderName):
    monkeypatch.setattr(settings_view.SettingsView, "_populate_host_apis", lambda self: None)
    monkeypatch.setattr(settings_view.SettingsView, "_refresh_microphones", lambda self: None)
    monkeypatch.setattr(settings_view.SettingsView, "update", lambda self: None)
    monkeypatch.setattr(settings_view, "create_secret_store", lambda *a, **k: _Secrets())
    view = settings_view.SettingsView()
    settings = AppSettings()
    settings.provider.peer_stt = peer_stt
    settings.overlay.peer_live_preview = True
    view.load_from_settings(settings, config_path=Path("settings.json"))
    view._sync_overlay_controls()
    return view


def test_the_settings_card_is_a_disabled_off_with_the_note_on_hover(monkeypatch) -> None:
    view = _settings_view(monkeypatch, STTProviderName.WHISPER)
    button = view._overlay_peer_preview_button
    assert button.disabled is True
    assert [n.value for n in _walk(button) if isinstance(n, ft.Text)] == [OFF]
    assert "Gemini Transcribe" in (button.tooltip or "")


def test_the_settings_card_works_for_soniox(monkeypatch) -> None:
    view = _settings_view(monkeypatch, STTProviderName.SONIOX)
    button = view._overlay_peer_preview_button
    assert button.disabled is False
    assert [n.value for n in _walk(button) if isinstance(n, ft.Text)] == [t("settings.option.on")]
