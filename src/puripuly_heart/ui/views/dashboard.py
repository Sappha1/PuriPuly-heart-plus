import asyncio
import contextlib
import weakref
import datetime
import functools
import logging
import time
from typing import Any, Callable

import flet as ft

logger = logging.getLogger(__name__)

from puripuly_heart.core.language import get_all_language_options, is_local_qwen_supported
from puripuly_heart.core.transliteration import transliterate_for_language
from puripuly_heart.ui.components.display_card import DisplayCard
from puripuly_heart.ui.components.language_modal import LanguageModal
from puripuly_heart.ui.components.settings import OptionItem, SettingsModal
from puripuly_heart.ui.fonts import font_for_language
from puripuly_heart.ui.i18n import get_locale, language_name, t
from puripuly_heart.ui.overlay_peer_contract import OverlayPeerConsumerContract
from puripuly_heart.ui.sent_text_undo import SentTextUndo, restore_after_native_undo
from puripuly_heart.ui.translation_errors import friendly_translation_error

_BUILD_TAG = "r673"  #increment each build so user can confirm version

# ── VRCT-style dark palette ──────────────────────────────────────────────────
_BG_MAIN = "#292b2e"
_BG_SIDEBAR = "#343639"
_BG_CHAT = "#292a2d"
_BG_INPUT = "#323336"
_BG_ROW_HOVER = "#4b4c4f"
_BG_ROW_DEFAULT = "#434447"
_BORDER_INPUT = "#5b5c5f"
_TEXT_PRIMARY = "#f2f2f2"
_TEXT_MUTED = "#a9aaae"
_TEXT_FAINT = "#7f8084"
_TOGGLE_ON = "#48a495"
# r371: find-in-chat highlight. Every hit gets the translucent amber; the one
# you are standing on goes opaque, which needs a dark foreground to stay legible
# against it (caption text is light).
_FIND_BAR_WIDTH = 330
_FIND_MATCH_BG = "#59FFB300"
_FIND_CURRENT_BG = "#FFB300"
_FIND_CURRENT_FG = "#1A1A1A"
_TOGGLE_OFF = "#535457"
_TOGGLE_ON_HOVER = "#55ac9e"
_TOGGLE_WARNING = "#cf7b1b"
_TOGGLE_ERROR = "#e03030"
_SENT_COLOR = "#6197b4"
_RECV_COLOR = "#a861b4"
_DIVIDER = "#4b4c4f"
_SCROLLBAR = "#4b4c4f"

CHAT_MAX_ENTRIES = 200
OVERLAY_FAILURE_REASON_ONLY_NOTICE_REASONS = {"steamvr_not_running"}


class _IsolatedEntry(ft.Container):
    """A chat entry the chat Column's diff walk does not descend into.

    r636: every appended transcript ran Column.update() over the whole capped
    log - ~1,800 controls for 200 entries, 18-19 ms per append (twice with
    extra-language lines), all to discover nothing inside the old entries had
    changed. Flet 0.28 skips the children of a control whose is_isolated() is
    True, so the walk touches 200 entries instead of 1,800 controls.

    The price: a change INSIDE an entry after it was added (extra-language
    lines, the pending->final rewrite, find highlights, speaker relabels) is no
    longer picked up by a list-level update - the mutated control, or the
    entry itself, must call its own .update(). entry.update() still walks the
    entry's subtree (isolation only applies when reached from a parent)."""

    def is_isolated(self) -> bool:
        return True


_CLIPBOARD_TYPED = None


def _typed_clipboard():
    """Private kernel32/user32 bindings for the CF_DIB image copy, argument and
    return types declared (mirrors desktop_overlay._typed_user32).

    r636: the copy went through the shared untyped ``ctypes.windll``, which on
    x64 truncates the HGLOBAL and the GlobalLock pointer to 32 bits. Verified
    live: GlobalLock returned NULL, memmove raised inside the suppress - AFTER
    EmptyClipboard - so the clipboard was left empty, the ~1 s PowerShell
    fallback refilled it, and the ~1 MB block leaked on every copy."""
    global _CLIPBOARD_TYPED
    if _CLIPBOARD_TYPED is not None:
        return _CLIPBOARD_TYPED
    import ctypes
    from ctypes import wintypes

    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.GlobalAlloc.restype = wintypes.HGLOBAL
    k32.GlobalAlloc.argtypes = [wintypes.UINT, ctypes.c_size_t]
    k32.GlobalLock.restype = ctypes.c_void_p
    k32.GlobalLock.argtypes = [wintypes.HGLOBAL]
    k32.GlobalUnlock.restype = wintypes.BOOL
    k32.GlobalUnlock.argtypes = [wintypes.HGLOBAL]
    k32.GlobalFree.restype = wintypes.HGLOBAL
    k32.GlobalFree.argtypes = [wintypes.HGLOBAL]
    u32 = ctypes.WinDLL("user32", use_last_error=True)
    u32.OpenClipboard.restype = wintypes.BOOL
    u32.OpenClipboard.argtypes = [wintypes.HWND]
    u32.EmptyClipboard.restype = wintypes.BOOL
    u32.EmptyClipboard.argtypes = []
    u32.SetClipboardData.restype = wintypes.HANDLE
    u32.SetClipboardData.argtypes = [wintypes.UINT, wintypes.HANDLE]
    u32.CloseClipboard.restype = wintypes.BOOL
    u32.CloseClipboard.argtypes = []
    _CLIPBOARD_TYPED = (k32, u32)
    return _CLIPBOARD_TYPED


class _ToggleRow(ft.Container):
    """VRCT-style horizontal toggle row: icon + label + pill indicator."""

    def __init__(self, icon: str, label: str, *, on_click):
        self._label_text = ft.Text(label, size=14, color=_TEXT_PRIMARY)
        # Small caption under the label showing the active model (e.g. "Qwen ASR 0.6B"),
        # so it's obvious at a glance which STT model is in use without right-clicking.
        self._sublabel_text = ft.Text("", size=9, color=_TEXT_FAINT, visible=False, no_wrap=True)
        label_col = ft.Column(
            [self._label_text, self._sublabel_text],
            spacing=0,
            tight=True,
            expand=True,
        )
        self._dot = ft.Container(width=10, height=10, border_radius=5, bgcolor=_TOGGLE_OFF)
        self._spinner = ft.ProgressRing(
            width=12, height=12, stroke_width=1.5, color=_TOGGLE_WARNING, visible=False
        )
        self._indicator = ft.Stack(
            [self._dot, self._spinner],
            width=12,
            height=12,
        )
        # Usage ring (paid translators): how much of the weekly budget, credit
        # or per-minute limit is left, with the percent in its centre. Hidden
        # unless a provider reports usage.
        self._meter = ft.ProgressRing(
            width=28, height=28, stroke_width=2.5, value=1.0,
            color=_TOGGLE_ON, bgcolor=_TOGGLE_OFF,
        )
        self._meter_text = ft.Text(
            "", size=8, weight=ft.FontWeight.BOLD, color=_TEXT_PRIMARY,
            text_align=ft.TextAlign.CENTER, no_wrap=True,
        )
        self._meter_box = ft.Stack(
            [
                self._meter,
                ft.Container(content=self._meter_text, width=28, height=28,
                             alignment=ft.alignment.center),
            ],
            width=28, height=28, visible=False,
        )

        self._icon = ft.Icon(icon, size=18, color=_TEXT_MUTED)
        self._icon.animate_opacity = 600
        super().__init__(
            content=ft.Row(
                [
                    self._icon,
                    label_col,
                    self._meter_box,
                    self._indicator,
                ],
                spacing=12,
                vertical_alignment=ft.CrossAxisAlignment.CENTER,
            ),
            padding=ft.padding.symmetric(horizontal=16, vertical=7),
            bgcolor=_BG_SIDEBAR,
            border_radius=6,
            on_click=on_click,
            on_hover=self._on_hover,
            ink=False,
        )
        self._state = False
        self._warning = False
        self._loading = False
        self._loading_since = 0.0
        # r607: rows now live inside bordered cards — hover must restore
        # whatever base the parent gave them, not the sidebar color
        self._base_bg = _BG_SIDEBAR

    def _on_hover(self, e):
        self.bgcolor = _BG_ROW_HOVER if e.data == "true" else self._base_bg
        self.update()

    def set_loading(self, loading: bool, progress: float | None = None) -> None:
        """Show the loading ring. progress=None spins indeterminately; 0.0-1.0 renders a
        determinate ring that fills up (used while the speech model downloads/loads)."""
        if loading and not self._loading:
            self._loading_since = time.monotonic()
        self._loading = loading
        self._spinner.value = (
            None if progress is None else max(0.02, min(1.0, float(progress)))
        )
        self._spinner.visible = loading
        self._dot.visible = not loading
        try:
            self._indicator.update()
        except Exception:
            pass

    @property
    def is_loading(self) -> bool:
        return bool(self._loading)

    def set_state(self, on: bool, *, warning: bool = False, error: bool = False):
        # While the row is mid-load and only a WARNING (becoming-ready) state lands,
        # keep the progress ring on screen instead of flashing an orange dot between
        # the filled ring and the green light. Failsafe: after 20s of loading, fall
        # back to the normal dot so a stuck warning is still visible.
        if (
            warning
            and not error
            and self._loading
            and (time.monotonic() - getattr(self, "_loading_since", 0.0)) < 20.0
        ):
            self._state = on
            self._warning = True
            return
        self._state = on
        self._warning = warning
        self._loading = False
        self._spinner.visible = False
        self._dot.visible = True
        if error:
            self._dot.bgcolor = _TOGGLE_ERROR
        elif warning:
            self._dot.bgcolor = _TOGGLE_WARNING
        elif on:
            self._dot.bgcolor = _TOGGLE_ON
        else:
            self._dot.bgcolor = _TOGGLE_OFF
        try:
            self._indicator.update()
        except Exception:
            try:
                self._dot.update()
            except Exception:
                pass

    def set_label(self, label: str):
        self._label_text.value = label
        try:
            self._label_text.update()
        except Exception:
            pass

    def set_sublabel(self, text: str, color: str | None = None):
        self._sublabel_text.value = text or ""
        self._sublabel_text.visible = bool(text)
        self._sublabel_text.color = color or _TEXT_FAINT
        try:
            self._sublabel_text.update()
        except Exception:
            pass

    def set_meter(
        self, fraction: float | None, color: str | None = None, *, unknown: bool = False
    ) -> None:
        """fraction 0..1 of what is left; None hides the ring, or with
        unknown=True shows an empty ring reading "--" (no number yet)."""
        if fraction is None and unknown:
            self._meter.value = 0.0
            self._meter_text.value = "--"
            self._meter_box.visible = True
        elif fraction is None:
            self._meter_box.visible = False
        else:
            value = max(0.0, min(1.0, float(fraction)))
            self._meter.value = value
            self._meter.color = color or _TOGGLE_ON
            self._meter_text.value = f"{round(value * 100)}%"
            self._meter_box.visible = True
        try:
            self._meter_box.update()
        except Exception:
            pass

    def set_tooltip(self, text: str):
        self.tooltip = text
        try:
            self.update()
        except Exception:
            pass


class _LangRow(ft.Container):
    """Compact language pair row: label | [src] → [tgt]"""

    _BTN_STYLE = ft.ButtonStyle(
        color={ft.ControlState.DEFAULT: _TEXT_PRIMARY, ft.ControlState.HOVERED: _TOGGLE_ON},
        padding=ft.padding.symmetric(horizontal=4, vertical=0),
        overlay_color=ft.Colors.TRANSPARENT,
        text_style=ft.TextStyle(size=12),
    )

    def __init__(self, label: str, src: str, tgt: str, *, on_src, on_tgt, on_swap):
        self._src_btn = ft.TextButton(src, on_click=on_src, style=self._BTN_STYLE)
        self._tgt_btn = ft.TextButton(tgt, on_click=on_tgt, style=self._BTN_STYLE)
        self._swap_btn = ft.Container(
            content=ft.Icon(ft.Icons.SWAP_HORIZ, size=14, color=_TEXT_FAINT),
            on_click=on_swap,
            tooltip=t("dashboard.tooltip.swap_languages"),
            padding=ft.padding.symmetric(horizontal=2, vertical=0),
            border_radius=3,
        )
        super().__init__(
            content=ft.Column(
                [
                    ft.Text(label, size=10, color=_TEXT_FAINT, text_align=ft.TextAlign.CENTER),
                    ft.Row(
                        [
                            self._src_btn,
                            self._swap_btn,
                            self._tgt_btn,
                        ],
                        spacing=0,
                        vertical_alignment=ft.CrossAxisAlignment.CENTER,
                        alignment=ft.MainAxisAlignment.CENTER,
                    ),
                ],
                spacing=0,
                tight=True,
                horizontal_alignment=ft.CrossAxisAlignment.CENTER,
            ),
            padding=ft.padding.symmetric(horizontal=12, vertical=6),
        )

    def set_languages(self, src: str, tgt: str):
        self._src_btn.text = src
        self._tgt_btn.text = tgt
        try:
            self._src_btn.update()
            self._tgt_btn.update()
        except Exception:
            pass


class _MiniIconBtn(ft.Container):
    """Compact icon + state-dot button for collapsed sidebar."""

    def __init__(self, icon: str, tooltip: str, *, on_click):
        self._icon = ft.Icon(icon, size=20, color=_TEXT_MUTED)
        self._dot = ft.Container(width=7, height=7, border_radius=3.5, bgcolor=_TOGGLE_OFF)
        super().__init__(
            content=ft.Stack(
                [
                    ft.Container(content=self._icon, alignment=ft.alignment.center, expand=True),
                    ft.Container(
                        content=self._dot,
                        alignment=ft.alignment.bottom_right,
                        padding=ft.padding.only(right=7, bottom=7),
                    ),
                ],
                width=44,
                height=40,
            ),
            width=44,
            height=40,
            border_radius=6,
            bgcolor=ft.Colors.TRANSPARENT,
            tooltip=tooltip,
            on_click=on_click,
            on_hover=self._on_hover,
        )

    def _on_hover(self, e):
        self.bgcolor = _BG_ROW_HOVER if e.data == "true" else ft.Colors.TRANSPARENT
        try:
            self.update()
        except Exception:
            pass

    def set_state(self, on: bool, *, warning: bool = False, error: bool = False):
        if error:
            self._dot.bgcolor = _TOGGLE_ERROR
            self._icon.color = _TOGGLE_ERROR
        elif warning:
            self._dot.bgcolor = _TOGGLE_WARNING
            self._icon.color = _TOGGLE_WARNING
        elif on:
            self._dot.bgcolor = _TOGGLE_ON
            self._icon.color = _TOGGLE_ON
        else:
            self._dot.bgcolor = _TOGGLE_OFF
            self._icon.color = _TEXT_MUTED
        try:
            self._dot.update()
            self._icon.update()
        except Exception:
            pass

    def set_tooltip(self, text: str) -> None:
        self.tooltip = text
        try:
            self.update()
        except Exception:
            pass


class _UpdateNavBtn(ft.Container):
    """Sidebar self-update button. Not rendered at all while up to date; morphs
    in place through the whole flow: teal download icon (available) → filling
    ring (downloading) → solid teal restart icon (staged, ready)."""

    def __init__(self, *, on_click):
        # Sized to match the settings gear button exactly (44x40 slot) so the
        # bottom nav row reads as one consistent set of controls.
        # Visual mass matches the bare 20px settings gear glyph next to it: a
        # 26px box/ring, not the 32px it used to be (which read oversized).
        self._icon = ft.Icon(ft.Icons.DOWNLOAD, size=16, color=_TOGGLE_ON)
        self._ring = ft.ProgressRing(
            value=0, width=26, height=26, stroke_width=2,
            color=_TOGGLE_WARNING, bgcolor="#3f4044", visible=False,
        )
        self._inner = ft.Container(
            content=self._icon, width=26, height=26, border_radius=6,
            alignment=ft.alignment.center,
            bgcolor="#2e4a45", border=ft.border.all(1, _TOGGLE_ON),
        )
        self._on_click_cb = on_click
        self._active = False
        super().__init__(
            content=ft.Stack(
                [
                    ft.Container(content=self._ring, alignment=ft.alignment.center, expand=True),
                    ft.Container(content=self._inner, alignment=ft.alignment.center, expand=True),
                ],
                width=44, height=40,
            ),
            width=44, height=40,
            border_radius=6,
            bgcolor=ft.Colors.TRANSPARENT,
            # The 44x40 slot is ALWAYS laid out; hiding is done via opacity so
            # the gear next to it never shifts when the button appears.
            visible=True,
            opacity=0.0,
            disabled=True,
            on_click=self._handle_click,
            on_hover=self._on_hover,
        )

    def _handle_click(self, e) -> None:
        if self._active and callable(self._on_click_cb):
            self._on_click_cb(e)

    def _on_hover(self, e):
        if not self._active:
            return
        self.bgcolor = _BG_ROW_HOVER if e.data == "true" else ft.Colors.TRANSPARENT
        try:
            self.update()
        except Exception:
            pass

    def set_flow(self, state: str, progress: float, visible: bool, tooltip: str) -> None:
        self._active = bool(visible)
        self.opacity = 1.0 if visible else 0.0
        self.disabled = not visible
        self.tooltip = (tooltip or None) if visible else None
        if not visible:
            self.bgcolor = ft.Colors.TRANSPARENT
        if state == "downloading":
            self._ring.visible = True
            # Floor keeps the arc visible from the first pixel of progress.
            self._ring.value = max(0.02, min(1.0, progress))
            self._inner.bgcolor = ft.Colors.TRANSPARENT
            self._inner.border = None
            self._icon.name = ft.Icons.ARROW_DOWNWARD
            self._icon.size = 12
            self._icon.color = _TOGGLE_WARNING
        elif state in ("ready", "restarting"):
            self._ring.visible = False
            self._inner.bgcolor = _TOGGLE_ON
            self._inner.border = None
            self._icon.name = ft.Icons.RESTART_ALT
            self._icon.size = 16
            self._icon.color = "#10322d"
        else:  # available (any hidden state renders the same defaults)
            self._ring.visible = False
            self._inner.bgcolor = "#2e4a45"
            self._inner.border = ft.border.all(1, _TOGGLE_ON)
            self._icon.name = ft.Icons.DOWNLOAD
            self._icon.size = 16
            self._icon.color = _TOGGLE_ON
        try:
            if self.page:
                self.update()
        except Exception:
            pass


class DashboardView(ft.Row):
    """VRCT-style dashboard: dark sidebar on left, chat panel on right."""

    _LANG_OPTIONS = get_all_language_options()

    def __init__(self):
        super().__init__(expand=True, spacing=0)

        # State
        self._sidebar_collapsed = False
        self.is_connected = False
        self.is_power_on = False
        self.is_translation_on = True
        self.is_stt_on = False
        self.show_pinyin = False
        self.show_romaji = False
        self.send_romaji = False
        self.send_pinyin = False
        self.show_latin = False
        self.send_latin = False
        # Pinyin grouped into words (péngyǒu) vs per-syllable (péng yǒu). Default grouped.
        self._pinyin_word_grouping = True
        self.on_pinyin_word_grouping_change: object = None  # callback(value: bool)
        # "Auto detect voice": incoming peer voice language auto-detected
        # instead of assumed to be the Target language (options menu pill).
        self._auto_detect_voice = False
        self.on_auto_detect_voice_change: object = None  # callback(value: bool)
        self._auto_detect_ignore_own = False
        self.on_auto_detect_ignore_own_change: object = None  # callback(value: bool)
        self._ignore_fillers = True
        self.on_ignore_fillers_change: object = None  # callback(value: bool)
        # "Separate text translation" pill (same options menu) — mirrors the
        # Settings row; ON = separate Text Translation box (unified OFF).
        self.on_separate_text_translation_change: object = None  # callback(value: bool)
        # Last target picked while separate mode was ON — the unified mirror
        # overwrites target, so this restores the pick when switching back.
        self._separate_target_pref = ""
        self.on_separate_target_pref_change: object = None  # callback(code: str)
        # Chatbox text format state (mirrors osc.chatbox_include_source + ui.chatbox_reading_only).
        self._chatbox_include_source = True
        self._chatbox_reading_only = False
        self.on_chatbox_format_change: object = None  # callback(fmt_id: str)
        # In-app chat LOG format — independent of the chatbox format, so
        # "send translation only in game, but log everything" works.
        self._chat_log_format = "orig_read_trans"
        self.on_chat_log_format_change: object = None  # callback(fmt_id: str)
        # Per-language chat reading lines (r284) — mirrors settings.ui.chat_show_*.
        self._chat_show_pinyin = True
        self._chat_show_romaji = True
        self._chat_show_romaja = True
        self._chat_show_latin = True
        self.on_chat_reading_flag_change: object = None  # callback(field, value)
        self.translation_needs_key = False
        self.stt_needs_key = False
        self.last_sent_text = t("dashboard.ready")
        self.history_items = []
        self._chat_entries: list[ft.Control] = []
        self._chat_list_view: ft.ListView | None = None
        # r371: find-in-chat (Ctrl+F). _find_originals maps id(Text) -> (control,
        # original value) so highlighting can be undone exactly; _find_matches is
        # every hit in screen order as (entry, text control, start, end).
        self._chat_entry_seq = 0
        self._find_visible = False
        self._find_query = ""
        self._find_matches: list = []
        self._find_index = -1
        self._find_originals: dict = {}
        # r636: entries are isolated, so highlighted Texts are pushed per
        # ENTRY: _find_lit_entries = entries carrying highlights right now,
        # _find_dirty_entries = entries whose texts changed since the last
        # _flush_find_highlights (both id(entry) -> entry).
        self._find_lit_entries: dict = {}
        self._find_dirty_entries: dict = {}
        self._find_bar = None
        self._find_field = None
        self._find_count = None
        # r375: Ctrl+F on an open bar arms a replacement, so the next keystroke
        # overwrites the query the way typing over a selection would.
        self._find_replace_armed = False
        self._find_replace_base = ""
        # Enter can arrive by two routes; this stops one keypress stepping twice.
        self._find_last_step = 0.0
        self._find_last_delta = 0
        self._single_turn_mode_backing: bool = True

        self._pending_sent_col: ft.Column | None = None
        self._translator_meter_caption = ""
        self._translator_account_notice: str | None = None
        # the notice text the user closed; it stays hidden until it changes
        self._translator_account_notice_dismissed: str | None = None
        self._pending_version: int = 0
        self._show_pending_echo: bool = True  # on by default; toggled in Settings
        self._chatbox_send_peer: bool = False  # toggled in Settings and dashboard header
        self._loopback_selected_only: bool = False  # loop back only selected peer languages
        self._loopback_translation_only: bool = False  # loop back only the final translation
        self._self_in_overlay: bool = True  # show spoken messages on overlay
        # translate the other person while they are still talking (overlay)
        self._overlay_peer_live_preview: bool = True
        self._typed_in_overlay: bool = True  # show typed messages on overlay
        self._stt_input_device: str = ""  # active mic device name for tooltip
        self._vrc_mute_sync: bool = False  # VRChat mute sync gate
        self._vrc_mute_sync_osc_state: bool | None = None  # None=not yet synced, True=VRC muted, False=VRC unmuted
        self._translation_showing_warning = False
        self._stt_showing_warning = False
        self._stt_showing_error = False
        self._peer_showing_error = False
        self._managed_auth_pending = False
        self._local_stt_notice_status: str | None = None
        self._local_stt_notice_percent: int | None = None
        self._overlay_peer_contract: OverlayPeerConsumerContract | None = None

        self._source_lang_code = "ko"
        self._target_lang_code = "en"
        self._extra_target_lang_codes: list[str] = []  # extra target languages (unlimited)
        self._peer_source_lang_code = ""  # empty = auto-detect; user sets via "Peer voice" card
        self._peer_target_lang_code = ""
        self._extra_peer_source_lang_codes: list[str] = []  # extra peer source languages (e.g. listen to JP + ZH)
        self._extra_peer_target_lang_codes: list[str] = []  # extra peer target languages
        self._extra_tgt_translit_cols: list[ft.Column] = []
        self._extra_peer_tgt_translit_cols: list[ft.Column] = []
        self._alt_source_lang_code: str | None = None  # second "you speak" language (None = hidden)
        self._active_preset: int = 0
        self._preset_data: list[dict] = [
            {"source": "en", "targets": ["zh-CN"]},
            {"source": "en", "targets": ["ja"]},
            {"source": "en", "targets": ["ko"]},
        ]
        self._message_input_focused = False
        self._sent_undo = SentTextUndo()
        self._last_chat_content_col: ft.Column | None = None
        self._filter_peer_lang_active: bool = True  # default ON: only show peer messages in configured language

        self._recent_source_langs: list[str] = []
        self._recent_target_langs: list[str] = []

        # Callbacks
        self.on_send_message = None
        self.on_toggle_translation = None
        # r603: callback(name) -> bool; True = the speaker's name is in the
        # live VRChat room roster (tag renders green as corroboration)
        self.on_speaker_in_room = None
        # r616: per-voice policy plumbing (mute / primary language)
        self.on_get_speaker_policy = None   # (name) -> (muted, lang)
        self.on_set_speaker_policy = None   # (name, muted=, language=)
        self.on_toggle_stt = None
        self.on_toggle_overlay = None
        self.on_toggle_peer_translation = None
        self.on_toggle_ocr = None  # (prototype) callback(enabled: bool)
        self.on_ocr_remove_module = None  # callback() — remove-module confirm flow
        self.on_ocr_prewarm_change = None  # (prototype) callback(bool)
        self.on_ocr_region_toggle = None  # (prototype) callback()
        self.on_ocr_region_state = None  # (prototype) -> bool (region set?)
        self.on_ocr_bubbles_change = None  # (prototype) callback(bool)
        self.on_ocr_scope_change = None  # (prototype) callback(bool)
        self._ocr_on = False   # replaced by the saved state below once prefs load
        # OCR menu preferences persist in the overlay config file (shared
        # with the manager, which reads the same keys for launch args).
        try:
            from puripuly_heart.ocr.manager import load_ocr_prefs

            _ocr_p = load_ocr_prefs()
        except Exception:
            _ocr_p = {}
        # Unified translation view: hide the separate "Text Translation" card
        # and make typed messages mirror the Voice "Translate from" (partner's)
        # language. Read here for the initial card layout; the Settings toggle
        # applies live via set_unified_translation().
        self._unified_translation = True
        try:
            import json as _json
            import os as _os
            _sp = _os.path.join(_os.path.expanduser("~"), "AppData", "Local",
                                "puripuly-heart", "settings.json")
            with open(_sp, encoding="utf-8") as _fh:
                _sd = _json.load(_fh)
            self._unified_translation = bool(
                _sd.get("ui", {}).get("unified_translation_ui", True))
            self._auto_detect_voice = bool(
                _sd.get("languages", {}).get("auto_detect_peer_voice", False))
            self._auto_detect_ignore_own = bool(
                _sd.get("languages", {}).get("auto_detect_ignore_own", False))
            self._ignore_fillers = bool(
                _sd.get("languages", {}).get("ignore_fillers", True))
            self._separate_target_pref = str(
                _sd.get("languages", {}).get("separate_target_language", ""))
            self._chat_log_format = str(
                _sd.get("ui", {}).get("chat_log_format", "orig_read_trans"))
            _ui_sd = _sd.get("ui", {})
            _loc_root = str(_ui_sd.get("locale", "") or "").lower().replace("_", "-").split("-")[0]
            self._chat_show_pinyin = bool(_ui_sd.get("chat_show_pinyin", _loc_root != "zh"))
            self._chat_show_romaji = bool(_ui_sd.get("chat_show_romaji", _loc_root != "ja"))
            self._chat_show_romaja = bool(_ui_sd.get("chat_show_romaja", _loc_root != "ko"))
            self._chat_show_latin = bool(_ui_sd.get("chat_show_latin", True))
            # The right-click menu state must reflect the SAVED choice — these
            # attrs were hardcoded True, so "show my text/messages" looked
            # re-enabled on every launch even though the saved False applied.
            self._self_in_overlay = bool(_ui_sd.get("self_in_overlay", True))
            self._typed_in_overlay = bool(_ui_sd.get("typed_in_overlay", True))
            self._overlay_peer_live_preview = bool(
                _sd.get("overlay", {}).get("peer_live_preview", True))
        except Exception:
            pass
        self._ocr_prewarm = bool(_ocr_p.get("prewarm", True))
        self._ocr_bubbles_only = bool(_ocr_p.get("bubbles_only", True))
        self._ocr_vrchat_only = bool(_ocr_p.get("vrchat_only", True))
        _wt = _ocr_p.get("window_title")
        self._ocr_window_title = (str(_wt) if _wt is not None
                                  else ("VRChat" if self._ocr_vrchat_only
                                        else ""))
        self.on_ocr_window_change = None  # (prototype) callback(title)
        self.on_ocr_window_list = None  # (prototype) -> list[str]
        self._ocr_foreign_only = bool(_ocr_p.get("foreign_only", True))
        self._ocr_ignore_names = bool(_ocr_p.get("ignore_names", True))
        self._ocr_ignore_pronouns = bool(_ocr_p.get("ignore_pronouns", True))
        self.on_ocr_ignore_pronouns_change = None  # (prototype) callback
        self._ocr_translate = bool(_ocr_p.get("translate", True))
        self.on_ocr_translate_change = None  # (prototype) callback(bool)
        self._ocr_xlat_service = str(_ocr_p.get("xlat_service", "bing"))
        self.on_ocr_xlat_service_change = None  # (prototype) callback(str)
        # Style/behavior prefs surfaced in the OCR menu (persisted, live).
        self._ocr_style = {
            "ocr_format": str(_ocr_p.get("ocr_format", "orig_pinyin_trans")),
            "ocr_place": str(_ocr_p.get("ocr_place", "cover")),
            "ocr_outline": str(_ocr_p.get("ocr_outline", "#ff2020")),
            "ocr_bg": str(_ocr_p.get("ocr_bg", "#14161a")),
            "ocr_bg_alpha": str(_ocr_p.get("ocr_bg_alpha", 100)),
            "ocr_text": str(_ocr_p.get("ocr_text", "auto")),
            "scan_mode": str(_ocr_p.get("scan_mode", "hold")),
            "scan_bind": str(_ocr_p.get("scan_bind", "E")),
            # ALT+E toggle out of the box — but only for FRESH configs; a
            # legacy config that set up a hold bind must not gain a
            # surprise toggle it never chose.
            "scan_bind_toggle": str(_ocr_p.get(
                "scan_bind_toggle",
                "ALT+E" if "scan_bind" not in _ocr_p else "")),
            "ocr_region_border": str(_ocr_p.get("ocr_region_border", 0)),
            "ocr_font_px": str(_ocr_p.get("ocr_font_px", 50)),
            "ocr_size_pinyin": str(_ocr_p.get("ocr_size_pinyin", 0)),
            "ocr_size_trans": str(_ocr_p.get("ocr_size_trans", 0)),
            "ocr_size_pronoun": str(_ocr_p.get("ocr_size_pronoun", 0)),
            "ocr_color_orig": str(_ocr_p.get("ocr_color_orig", "")),
            "ocr_color_trans": str(_ocr_p.get("ocr_color_trans", "")),
            "ocr_color_pinyin": str(_ocr_p.get("ocr_color_pinyin", "")),
            "ocr_color_pronoun": str(_ocr_p.get("ocr_color_pronoun", "")),
            "ocr_pinyin_tone": str(_ocr_p.get("ocr_pinyin_tone", 1)),
            "ocr_pinyin_group": str(_ocr_p.get("ocr_pinyin_group", 1)),
            "ignore_groups": str(_ocr_p.get("ignore_groups", 1)),
            # PrintScreen debug composites — OFF by default, for bug reports.
            "debug_shots": str(_ocr_p.get("debug_shots", 0)),
        }
        if "scan_bind_toggle" not in _ocr_p:
            # ONE-TIME legacy migration, keyed on the CONFIG FILE: a single
            # scan_bind fills the slot its old scan_mode selected. (Keying
            # this on the in-memory dict re-ran it every app launch and
            # scrambled saved binds — "it forgets my binds each version".)
            if self._ocr_style["scan_mode"] == "toggle":
                self._ocr_style["scan_bind_toggle"] = \
                    self._ocr_style["scan_bind"]
                self._ocr_style["scan_bind"] = ""
        self.on_ocr_style_change = None  # (prototype) callback(key, value)
        self.ocr_log_chat = bool(_ocr_p.get("log_chat", False))
        # r515: paste an image into the Chat tab and OCR it locally
        self.ocr_paste_chat = bool(_ocr_p.get("paste_chat", True))
        # r519: OCR used to start OFF after every update even when the user
        # left it on — remember it like the other module switches.
        self._ocr_want_on = bool(_ocr_p.get("ocr_on", False))
        self._ocr_running = False
        self._paste_entries: dict = {}
        self.on_ocr_paste_reader = None   # () -> bool: ensure a reader is up
        with contextlib.suppress(Exception):
            # stale requests from a previous run must never be replayed
            from pathlib import Path as _P

            _rq = (_P.home() / "AppData" / "Local" / "puripuly-heart"
                   / "ocr_paste_req.jsonl")
            if _rq.exists():
                _rq.write_text("", encoding="utf-8")
        self.on_ocr_foreign_change = None  # (prototype) callback(bool)
        self.on_ocr_ignore_names_change = None  # (prototype) callback(bool)
        self.on_ocr_region_set = None  # (prototype) callback() — fresh drag
        self.on_language_change = None
        self.on_recent_languages_change = None
        self.on_nav_change: Callable[[int], None] | None = None
        self.on_filter_peer_by_target_languages_change = None
        self.runtime_log_detailed: Callable[..., bool | None] | None = None

        self._build_ui()

    # ── Build ────────────────────────────────────────────────────────────────

    def _build_ui(self):
        # ── Toggle rows ──────────────────────────────────────────────────────
        self._row_stt = _ToggleRow(ft.Icons.MIC, t("dashboard.stt_label"), on_click=self._on_stt_click)
        self._row_stt.tooltip = t("dashboard.tooltip.stt_row")
        self._row_peer = _ToggleRow(ft.Icons.RECORD_VOICE_OVER, t("dashboard.peer_label"), on_click=self._on_peer_click)
        # r606: in-card audio-source pill (user request) — shows what PEER
        # is listening to and opens the same picker Settings uses
        self.on_peer_source_click = None      # callback() -> open picker
        self._peer_source_label = ft.Text(
            t("settings.default_option", default="Auto"),
            size=11, color=_TEXT_MUTED, no_wrap=True,
            overflow=ft.TextOverflow.ELLIPSIS, expand=True)
        self._peer_source_icon = ft.Icon(ft.Icons.SPEAKER_OUTLINED, size=14,
                                         color=_TEXT_MUTED)
        self._peer_source_icon_slot = ft.Container(
            content=self._peer_source_icon, width=18, height=18,
            alignment=ft.alignment.center)
        self._peer_source_row = ft.Container(
            content=ft.Row([
                self._peer_source_icon_slot,
                self._peer_source_label,
                ft.Icon(ft.Icons.KEYBOARD_ARROW_DOWN, size=14,
                        color=_TEXT_FAINT),
            ], spacing=8,
               vertical_alignment=ft.CrossAxisAlignment.CENTER),
            bgcolor="#2b2d30", border_radius=6,
            border=ft.border.all(1, "#3f4246"),
            padding=ft.padding.symmetric(horizontal=10, vertical=6),
            margin=ft.margin.only(left=16, right=16, top=2, bottom=2),
            on_click=lambda e: (self.on_peer_source_click()
                                if callable(self.on_peer_source_click)
                                else None),
        )
        self._row_peer.tooltip = t("dashboard.tooltip.peer_row")
        self._row_trans = _ToggleRow(ft.Icons.TRANSLATE, t("dashboard.trans_label"), on_click=self._on_trans_click)
        self._row_overlay = _ToggleRow(ft.Icons.SUBTITLES, t("dashboard.overlay_label"), on_click=self._on_overlay_click)
        self._overlay_header_btn: ft.Container | None = None  # built later in chat header
        # (control, i18n_key) pairs for tooltips set once at construction. apply_locale
        # re-applies them so a runtime UI-language change updates the hover text too
        # (Flet tooltips don't re-evaluate t() on their own).
        self._static_tooltip_registry: list[tuple[Any, str]] = []

        self._sync_stt_button_state()
        self._sync_translation_button_state()
        self._sync_overlay_peer_buttons()

        # ── Language settings panel ──────────────────────────────────────────
        def _make_tab_btn(label: str, idx: int) -> ft.Container:
            is_active = (idx == self._active_preset)
            txt = ft.Text(
                label,
                size=12,
                color="#ffffff" if is_active else _TEXT_FAINT,
                weight=ft.FontWeight.W_700 if is_active else ft.FontWeight.NORMAL,
                text_align=ft.TextAlign.CENTER,
            )
            return ft.Container(
                content=txt,
                expand=True,
                height=22,
                bgcolor=_TOGGLE_ON if is_active else "#33363a",
                border_radius=6,
                alignment=ft.alignment.center,
                on_click=lambda _, i=idx: self._on_preset_tab_click(i),
                on_hover=lambda e, t=txt: (
                    setattr(t, "color", "#ffffff" if e.data == "true" else (
                        "#ffffff" if t.weight == ft.FontWeight.W_700 else _TEXT_FAINT
                    ))
                    or (t.update() if t.page else None)
                ),
            )

        self._preset_tab_containers: list[ft.Container] = [
            _make_tab_btn("1", 0),
            _make_tab_btn("2", 1),
            _make_tab_btn("3", 2),
        ]

        def _make_lang_card(text: str, on_click) -> ft.Container:
            lbl = ft.Text(text, size=12, color=_TEXT_MUTED, no_wrap=True,
                         overflow=ft.TextOverflow.ELLIPSIS, text_align=ft.TextAlign.CENTER,
                         expand=True)
            arrow = ft.Icon(ft.Icons.CHEVRON_RIGHT, size=12, color=_TEXT_FAINT)
            return ft.Container(
                content=ft.Row(
                    [lbl, arrow],
                    spacing=2,
                    vertical_alignment=ft.CrossAxisAlignment.CENTER,
                ),
                bgcolor="#2b2d30",
                border_radius=6,
                border=ft.border.all(1, "#3f4246"),
                padding=ft.padding.symmetric(horizontal=8, vertical=5),
                on_click=on_click,
                on_hover=lambda e, l=lbl: (
                    setattr(l, "color", _TOGGLE_ON if e.data == "true" else _TEXT_MUTED)
                    or (l.update() if l.page else None)
                ),
            )

        self._src_lang_card = _make_lang_card(
            language_name(self._source_lang_code), self._open_source_dialog
        )
        self._alt_src_lang_card = _make_lang_card(
            language_name(self._alt_source_lang_code or "ko"), self._open_alt_source_dialog
        )
        self._tgt1_lang_card = _make_lang_card(
            language_name(self._target_lang_code), self._open_target_dialog
        )
        # Inline transliteration chip rows (Show / Send Pinyin|Romaji)
        self._tgt1_translit_col = self._build_translit_col(self._target_lang_code)
        # Generic romanization toggle ("Show/Send Latin") shown only when your voice
        # or the peer voice is Auto Detect — so romanization can still be enabled when
        # the language isn't fixed (e.g. auto-detected Korean → romaja in the logs).
        self._auto_translit_col = self._build_translit_col("")
        self._auto_translit_col.visible = self._auto_translit_should_show()

        # + button next to tgt1 card — always visible, adds another target language
        self._plus_btn = ft.Container(
            content=ft.Icon(ft.Icons.ADD_CIRCLE_OUTLINE, size=14, color=_TEXT_FAINT),
            on_click=self._on_add_extra_target,
            tooltip=t("dashboard.tooltip.add_target"),
            padding=ft.padding.only(left=4),
        )

        # Fixed width for button slot so all card rows align identically
        _BTN_SLOT = 22

        # Dynamic column for extra target rows (rebuilt when targets change)
        self._extra_tgt_rows_col = ft.Column(
            [],
            spacing=3,
            horizontal_alignment=ft.CrossAxisAlignment.STRETCH,
        )

        self._swap_row_text = None  # no longer used
        swap_row = ft.Row(
            [
                ft.Container(
                    content=ft.Icon(ft.Icons.SWAP_VERT, size=14, color=_TEXT_FAINT),
                    expand=True,
                    alignment=ft.alignment.center,
                    on_click=self._swap_languages,
                    on_hover=self._on_swap_hover,
                    padding=ft.padding.symmetric(vertical=2),
                ),
                ft.Container(width=_BTN_SLOT),
            ],
            spacing=4,
        )

        _your_lang_info = ft.Container(
            content=ft.Icon(ft.Icons.INFO_OUTLINE, size=11, color="#5a5b60"),
            tooltip=t("dashboard.tooltip.your_language_info"),
            padding=ft.padding.only(left=4),
        )
        self._static_tooltip_registry.append((_your_lang_info, "dashboard.tooltip.your_language_info"))
        self._lbl_your_language = ft.Text(t("dashboard.your_language"), size=10, color="#c8c9cc")
        _your_lang_label_row = ft.Row(
            [
                self._lbl_your_language,
                _your_lang_info,
            ],
            spacing=0,
            vertical_alignment=ft.CrossAxisAlignment.CENTER,
            alignment=ft.MainAxisAlignment.CENTER,
        )

        # All card rows share the same structure: [card (expand), fixed-width slot]
        # so every card is the same width regardless of which slot has a button.
        self._src_lang_card.expand = True
        self._tgt1_lang_card.expand = True

        _src_row = ft.Row(
            [self._src_lang_card, ft.Container(width=_BTN_SLOT)],
            spacing=4,
            vertical_alignment=ft.CrossAxisAlignment.CENTER,
        )
        # Voice auto-detect badge: shows at a glance whether incoming voice is
        # auto-detected (teal) or pinned to specific language(s) (grey), and
        # toggles it with one click — the state used to be buried in the
        # options menu while silently deciding which languages get filtered.
        # Lives INSIDE the fixed button slot, stacked above +, so it never
        # steals width from the language card.
        self._auto_detect_badge_icons = []

        def _make_auto_detect_badge() -> ft.Container:
            icon = ft.Icon(
                ft.Icons.AUTO_AWESOME, size=13,
                color=_TOGGLE_ON if self._auto_detect_voice else _TEXT_FAINT,
            )
            self._auto_detect_badge_icons.append(icon)
            badge = ft.Container(
                content=icon,
                tooltip=t("dashboard.tooltip.auto_detect_badge"),
                on_click=self._on_auto_detect_badge_click,
                padding=ft.padding.only(left=4),
            )
            self._static_tooltip_registry.append(
                (badge, "dashboard.tooltip.auto_detect_badge"))
            return badge

        self._make_auto_detect_badge = _make_auto_detect_badge
        _tgt_plus_slot = ft.Container(
            content=self._plus_btn, width=_BTN_SLOT,
            alignment=ft.alignment.center_left,
        )
        _tgt1_with_plus = ft.Row(
            [self._tgt1_lang_card, _tgt_plus_slot],
            spacing=4,
            vertical_alignment=ft.CrossAxisAlignment.CENTER,
        )

        # Alt-source (bilingual quick-switch) controls — must be defined before lang_panel
        self._src_plus_btn = ft.Container(
            content=ft.Icon(ft.Icons.ADD_CIRCLE_OUTLINE, size=14, color=_TEXT_FAINT),
            on_click=self._on_add_alt_source,
            tooltip=t("dashboard.tooltip.add_second_spoken"),
            visible=self._alt_source_lang_code is None,
            padding=ft.padding.only(left=4),
        )
        self._src_minus_btn = ft.Container(
            content=ft.Icon(ft.Icons.REMOVE_CIRCLE_OUTLINE, size=14, color=_TEXT_FAINT),
            on_click=self._on_remove_alt_source,
            tooltip=t("dashboard.tooltip.remove_second_spoken"),
            padding=ft.padding.only(left=4),
        )
        self._src_lang_card.expand = True
        self._alt_src_lang_card.expand = True
        _src_plus_slot = ft.Container(
            content=self._src_plus_btn,
            width=_BTN_SLOT,
            alignment=ft.alignment.center_left,
        )
        _src_with_plus = ft.Row(
            [self._src_lang_card, _src_plus_slot],
            spacing=4,
            vertical_alignment=ft.CrossAxisAlignment.CENTER,
        )
        self._alt_src_row = ft.Column(
            [
                ft.Row(
                    [self._alt_src_lang_card, self._src_minus_btn],
                    spacing=4,
                    vertical_alignment=ft.CrossAxisAlignment.CENTER,
                ),
            ],
            spacing=3,
            horizontal_alignment=ft.CrossAxisAlignment.STRETCH,
            visible=self._alt_source_lang_code is not None,
        )

        self._preset_tabs_row = ft.Row(
            self._preset_tab_containers,
            spacing=6,
            alignment=ft.MainAxisAlignment.CENTER,
        )
        self._lbl_translate_to = ft.Text(t("dashboard.translate_to"), size=10, color="#c8c9cc")
        _translate_to_info = ft.Container(
            content=ft.Icon(ft.Icons.INFO_OUTLINE, size=11, color=_TEXT_FAINT),
            tooltip=t("dashboard.tooltip.translate_to"),
            padding=ft.padding.only(left=2),
        )
        self._static_tooltip_registry.append(
            (_translate_to_info, "dashboard.tooltip.translate_to"))
        _translate_to_label = ft.Row(
            [self._lbl_translate_to, _translate_to_info],
            spacing=0,
            vertical_alignment=ft.CrossAxisAlignment.CENTER,
        )
        lang_panel = ft.Container(
            content=ft.Column(
                [
                    _translate_to_label,
                    _tgt1_with_plus,
                    self._tgt1_translit_col,
                    self._auto_translit_col,
                    self._extra_tgt_rows_col,
                ],
                spacing=3,
                tight=True,
                horizontal_alignment=ft.CrossAxisAlignment.STRETCH,
            ),
            padding=ft.padding.only(top=8),
        )

        # ── Peer language panel (vertical layout, matches main section) ─────────
        self._peer_src_card = _make_lang_card(
            language_name(self._effective_peer_source_lang_code()),
            self._open_peer_source_dialog,
        )
        self._peer_tgt_card = _make_lang_card(
            language_name(self._effective_peer_target_lang_code()),
            self._open_peer_target_dialog,
        )
        self._peer_plus_btn = ft.Container(
            content=ft.Icon(ft.Icons.ADD_CIRCLE_OUTLINE, size=14, color=_TEXT_FAINT),
            on_click=self._on_add_extra_peer_target,
            tooltip=t("dashboard.tooltip.add_peer_target"),
            padding=ft.padding.only(left=4),
        )
        self._peer_src_card.expand = True
        self._peer_tgt_card.expand = True
        self._peer_src_plus_btn = ft.Container(
            content=ft.Icon(ft.Icons.ADD_CIRCLE_OUTLINE, size=14, color=_TEXT_FAINT),
            on_click=self._on_add_extra_peer_source,
            tooltip=t("dashboard.tooltip.listen_another_peer"),
            padding=ft.padding.only(left=4),
        )
        self._peer_src_plus_slot = ft.Container(
            content=self._peer_src_plus_btn,
            width=_BTN_SLOT,
            alignment=ft.alignment.center_left,
        )
        _peer_src_row = ft.Row(
            [self._peer_src_card, self._peer_src_plus_slot],
            spacing=4,
            vertical_alignment=ft.CrossAxisAlignment.CENTER,
        )
        self._extra_peer_src_rows_col = ft.Column(
            [],
            spacing=3,
            horizontal_alignment=ft.CrossAxisAlignment.STRETCH,
        )
        _peer_tgt_plus_slot = ft.Container(content=self._peer_plus_btn, width=_BTN_SLOT, alignment=ft.alignment.center_left)
        _peer_tgt_with_plus = ft.Row(
            [self._peer_tgt_card, _peer_tgt_plus_slot],
            spacing=4,
            vertical_alignment=ft.CrossAxisAlignment.CENTER,
        )
        self._extra_peer_tgt_rows_col = ft.Column(
            [],
            spacing=3,
            horizontal_alignment=ft.CrossAxisAlignment.STRETCH,
        )
        self._lbl_you_speak = ft.Text(t("dashboard.you_speak"), size=10, color="#c8c9cc")
        _you_speak_info = ft.Container(
            content=ft.Icon(ft.Icons.INFO_OUTLINE, size=11, color=_TEXT_FAINT),
            tooltip=t("dashboard.tooltip.your_spoken_lang"),
            padding=ft.padding.only(left=2),
        )
        self._static_tooltip_registry.append((_you_speak_info, "dashboard.tooltip.your_spoken_lang"))
        _peer_speaks_info = ft.Container(
            content=ft.Icon(ft.Icons.INFO_OUTLINE, size=11, color=_TEXT_FAINT),
            tooltip=t("dashboard.tooltip.peer_spoken_lang"),
            padding=ft.padding.only(left=2),
        )
        self._static_tooltip_registry.append((_peer_speaks_info, "dashboard.tooltip.peer_spoken_lang"))
        self._lbl_peer_voice = ft.Text(t("dashboard.language.peer"), size=10, color="#c8c9cc")
        self._peer_panel = ft.Container(
            content=ft.Column(
                [
                    # "Your language" first, then "Target language" below.
                    # r608: the swap arrow rides this row right-aligned, so
                    # it sits directly above the (+) beside the picker
                    ft.Row(
                        [self._lbl_you_speak, _you_speak_info,
                         ft.Container(expand=True),
                         self._build_lang_swap_btn()],
                        spacing=0,
                        vertical_alignment=ft.CrossAxisAlignment.CENTER,
                    ),
                    _src_with_plus,
                    self._alt_src_row,
                    ft.Divider(height=5, color=_DIVIDER, thickness=1),
                    ft.Row(
                        [
                            self._lbl_peer_voice,
                            _peer_speaks_info,
                            ft.Container(expand=True),
                            # Same 4px gap + fixed slot as the card rows below,
                            # so the badge sits exactly over the +/- column.
                            ft.Container(width=4),
                            ft.Container(
                                content=self._make_auto_detect_badge(),
                                width=_BTN_SLOT,
                                alignment=ft.alignment.center_left,
                            ),
                        ],
                        spacing=0,
                        vertical_alignment=ft.CrossAxisAlignment.CENTER,
                    ),
                    _peer_src_row,
                    self._extra_peer_src_rows_col,
                ],
                spacing=3,
                horizontal_alignment=ft.CrossAxisAlignment.STRETCH,
                tight=True,
            ),
            padding=ft.padding.only(top=5),
        )
        # Compat shims — not shown in UI but kept so _refresh_language_rows doesn't crash
        self._self_lang_row = None
        self._peer_lang_row = None
        self._lang_panel = lang_panel
        # Initial muted state matches TRANS (off at construction until synced).
        lang_panel.opacity = 1.0 if self.is_translation_on else 0.45
        self._peer_panel.opacity = 1.0 if self.is_translation_on else 0.45

        # ── Sidebar nav — only Settings gear (others in top bar when active) ──
        self._sidebar_nav_icons: list[ft.Icon] = [
            ft.Icon(ft.Icons.GRID_VIEW, size=20, color=_TOGGLE_ON),   # idx 0 dashboard
            ft.Icon(ft.Icons.SETTINGS, size=20, color=_TEXT_FAINT),   # idx 1 settings
            ft.Icon(ft.Icons.ARTICLE, size=20, color=_TEXT_FAINT),    # idx 2 logs
            ft.Icon(ft.Icons.INFO_OUTLINE, size=20, color=_TEXT_FAINT), # idx 3 about
        ]
        gear_icon = self._sidebar_nav_icons[1]
        gear_btn = ft.Container(
            content=gear_icon,
            width=44,
            height=40,
            alignment=ft.alignment.center,
            border_radius=6,
            bgcolor=ft.Colors.TRANSPARENT,
            on_click=lambda _: self._on_sidebar_nav_click(1),
            on_hover=lambda e: self._on_sidebar_nav_hover(e, 1),
        )
        # ── Self-update button (hidden unless an update exists) ──────────────
        self.on_update_click: object = None  # callback() — download / restart per flow state
        self._update_btn = _UpdateNavBtn(on_click=self._on_update_btn_click)
        self._mini_update_btn = _UpdateNavBtn(on_click=self._on_update_btn_click)
        # ── Translator selector button ────────────────────────────────────────
        self._translator_label_text = ft.Text(
            t("dashboard.modal.translator"), size=10, color=_TEXT_FAINT, weight=ft.FontWeight.W_600,
            text_align=ft.TextAlign.CENTER,
        )
        self._translator_value_text = ft.Text(
            "—", size=11, color=_TEXT_MUTED, text_align=ft.TextAlign.LEFT,
            no_wrap=True, overflow=ft.TextOverflow.ELLIPSIS, expand=True,
        )
        self._translator_btn = ft.Container(
            content=ft.Row(
                [
                    ft.Icon(ft.Icons.BOLT, size=13, color=_TEXT_FAINT),
                    self._translator_value_text,
                    ft.Icon(ft.Icons.EXPAND_MORE, size=13, color=_TEXT_FAINT),
                ],
                spacing=4,
                vertical_alignment=ft.CrossAxisAlignment.CENTER,
                tight=False,
            ),
            padding=ft.padding.symmetric(horizontal=8, vertical=7),
            border_radius=6,
            bgcolor="#252628",
            border=ft.border.all(1, "#4a4b4f"),
            on_click=self._on_translator_btn_click,
            on_hover=lambda e: (
                setattr(e.control, "bgcolor", "#2e3032" if e.data == "true" else "#252628")
                or setattr(e.control, "border", ft.border.all(1, _TOGGLE_ON if e.data == "true" else "#4a4b4f"))
                or (e.control.update() if e.control.page else None)
            ),
            tooltip=t("dashboard.tooltip.change_model"),
            expand=True,
        )
        self.on_translator_change: object = None  # callback(model_value: str)
        self.on_request_current_translator: object = None  # callback() → live model value
        # Whisper availability (its model downloads from HuggingFace, which can be blocked).
        # When unavailable, the STT picker greys Whisper out with this reason instead of
        # letting the user pick a model that can't load.
        self._whisper_available: bool = True
        self._whisper_unavailable_reason: str = ""
        self.on_request_deepl_usage_refresh: object = None  # callback() → refresh translator usage
        # floating chat window: every new chat line is mirrored here, and the
        # gear menu toggles the window (callbacks set by the app)
        self.on_chat_entry_mirror: object = None
        self.on_toggle_floating_chat: object = None
        self.floating_chat_open: object = None  # callable -> bool
        self._current_translator_label: str = ""
        self._translator_usage_text: str | None = None  # API-usage line for TRANS tooltip
        self.on_stt_provider_change: object = None  # callback(provider_value: str)
        self.on_peer_stt_provider_change: object = None  # callback(provider_value: str)
        self._stt_provider_has_key: dict[str, bool] = {}  # provider_value → has key
        self._translator_model_has_key: dict[str, bool] = {}  # model_value → has key
        self.on_transliteration_change: object = None  # callback(show_pinyin, send_pinyin, show_romaji, send_romaji)
        self.on_overlay_lock_change: object = None  # callback(locked: bool)
        self.on_chatbox_send_peer_toggle: object = None  # callback(value: bool)
        self.on_loopback_mode_change: object = None  # callback(selected_only: bool)
        self.on_loopback_translation_only_change: object = None  # callback(translation_only: bool)
        self.on_self_in_overlay_toggle: object = None  # callback(value: bool) — spoken
        self.on_overlay_peer_preview_toggle: object = None  # callback(value: bool)
        self.on_typed_in_overlay_toggle: object = None  # callback(value: bool) — typed
        self.on_vrc_mute_sync_toggle: object = None  # callback(value: bool)
        self.on_open_settings_page: object = None  # callback() -> open the Settings tab
        self.on_overlay_transparency_change: object = None  # callback(alpha: float)
        # r362/r363: caption appearance, shared by the desktop and VR overlays.
        self.on_overlay_edge_style_change: object = None  # callback(style: str)
        self.on_overlay_text_background_change: object = None  # callback(alpha: float)
        self._overlay_edge_style: str = "shadow"
        self._overlay_text_background_alpha: float = 0.0
        self.on_overlay_mode_select: object = None  # callback(mode: "auto"|"steamvr"|"desktop")
        self.on_overlay_single_turn_change: object = None  # callback(value: bool)
        self.on_overlay_display_toggle: object = None  # callback(field: str, value: bool)
        self.on_overlay_size_select: object = None  # callback(size_preset: str)
        self._overlay_size_preset: str = "small"  # current desktop size preset; synced from settings
        self._overlay_show_original: bool = True
        self._overlay_show_translation: bool = True
        self._overlay_show_romanization: bool = True
        self._overlay_show_pinyin: bool = True
        self._overlay_show_romaji: bool = True
        self._overlay_show_romaja: bool = True
        self._overlay_show_latin: bool = True
        self._overlay_locked: bool = False
        self._overlay_background_alpha: float = 0.5
        self._overlay_target_pref: str = "steamvr"  # stored preference (not active)
        self._overlay_auto_switch: bool = True
        self._overlay_single_turn: bool = True
        self._overlay_active: bool = False  # overlay currently on
        self._overlay_mode_value: str | None = None  # resolved target (steamvr/desktop)

        self._sidebar_nav_row = ft.Container(
            content=ft.Row(
                # Invisible counterweight mirrors the update button's reserved
                # slot so the gear sits dead-center whether or not an update is
                # showing; the update button fades in to the gear's right.
                [ft.Container(width=44, height=40), self._update_btn],
                spacing=6,
                alignment=ft.MainAxisAlignment.CENTER,
                vertical_alignment=ft.CrossAxisAlignment.CENTER,
            ),
            padding=ft.padding.symmetric(horizontal=8, vertical=6),
        )

        # ── Sidebar collapse support ─────────────────────────────────────────
        self._mini_stt_btn = _MiniIconBtn(ft.Icons.MIC, t("dashboard.stt_label"), on_click=self._on_stt_click)
        self._mini_peer_btn = _MiniIconBtn(ft.Icons.RECORD_VOICE_OVER, t("dashboard.peer_label"), on_click=self._on_peer_click)
        self._mini_trans_btn = _MiniIconBtn(ft.Icons.TRANSLATE, t("dashboard.trans_label"), on_click=self._on_trans_click)
        self._mini_gear_btn = _MiniIconBtn(ft.Icons.SETTINGS, t("dashboard.tooltip.settings"), on_click=lambda _: self._on_sidebar_nav_click(1))
        self._mini_lang_text = ft.Text(
            "—", size=9, color=_TEXT_FAINT, text_align=ft.TextAlign.CENTER,
            no_wrap=True, overflow=ft.TextOverflow.ELLIPSIS,
            tooltip=t("dashboard.tooltip.language_settings_expand"),
        )
        _mini_lang_tap = ft.GestureDetector(
            content=ft.Container(
                content=self._mini_lang_text,
                width=44, alignment=ft.alignment.center,
                padding=ft.padding.symmetric(vertical=3),
                border_radius=4,
                on_hover=lambda e: (
                    setattr(e.control, "bgcolor", "#3f4044" if e.data == "true" else ft.Colors.TRANSPARENT)
                    or (e.control.update() if e.control.page else None)
                ),
            ),
            on_tap=self._on_sidebar_collapse_click,
        )
        self._mini_content = ft.Column(
            [
                ft.Container(height=4),
                self._mini_stt_btn,
                self._mini_peer_btn,
                self._mini_trans_btn,
                ft.Divider(height=1, color=_DIVIDER, thickness=1),
                _mini_lang_tap,
                ft.Divider(height=1, color=_DIVIDER, thickness=1),
                self._mini_update_btn,
            ],
            spacing=4,
            horizontal_alignment=ft.CrossAxisAlignment.CENTER,
            visible=False,
        )
        # Sync initial mini states
        self._mini_stt_btn.set_state(self.is_stt_on)
        self._mini_trans_btn.set_state(self.is_translation_on)

        # ── Sidebar header ───────────────────────────────────────────────────
        self._collapse_icon = ft.Icon(ft.Icons.CHEVRON_LEFT, size=16, color=_TEXT_FAINT)
        self._collapse_btn_ctrl = ft.Container(
            content=self._collapse_icon,
            on_click=self._on_sidebar_collapse_click,
            tooltip=t("dashboard.tooltip.collapse_sidebar"),
            padding=ft.padding.all(4),
            border_radius=4,
            on_hover=lambda e: (
                setattr(e.control, "bgcolor", "#3f4044" if e.data == "true" else ft.Colors.TRANSPARENT)
                or (e.control.update() if e.control.page else None)
            ),
        )
        self._sidebar_puri_text = ft.Text("PuriPulyHeart+", size=14, weight=ft.FontWeight.BOLD, color=_TOGGLE_ON)
        self._sidebar_tag_text = ft.Text(_BUILD_TAG, size=10, color=_TEXT_FAINT)
        # r332 (user request): the app name + build is now a menu — "Check for
        # updates" and "What's new" belong next to the version they act on,
        # instead of only living in Settings/About.
        self._sidebar_title_button = ft.GestureDetector(
            content=ft.Container(
                content=ft.Row(
                    [self._sidebar_puri_text, self._sidebar_tag_text],
                    spacing=6,
                    tight=True,
                    vertical_alignment=ft.CrossAxisAlignment.CENTER,
                ),
                padding=ft.padding.symmetric(horizontal=4, vertical=2),
                border_radius=4,
                tooltip=t("dashboard.tooltip.title_menu"),
                on_hover=lambda e: (
                    setattr(
                        e.control,
                        "bgcolor",
                        "#3f4044" if e.data == "true" else ft.Colors.TRANSPARENT,
                    )
                    or (e.control.update() if e.control.page else None)
                ),
            ),
            mouse_cursor=ft.MouseCursor.CLICK,
            on_tap_down=self._on_title_menu_tap,
        )
        self._sidebar_header_spacer = ft.Container(expand=True)
        self._sidebar_header_row = ft.Row(
            [
                self._sidebar_title_button,
                self._sidebar_header_spacer,
                self._collapse_btn_ctrl,
            ],
            spacing=6,
            vertical_alignment=ft.CrossAxisAlignment.CENTER,
        )
        self._sidebar_header = ft.Container(
            content=self._sidebar_header_row,
            padding=ft.padding.symmetric(horizontal=16, vertical=10),
        )

        # ── Sidebar ──────────────────────────────────────────────────────────
        # Middle section is scrollable so the gear icon always stays visible
        # even when Target Language 2 is added.
        _CARD_BG = "#2b2d30"
        _CARD_BORDER = "#43464a"
        _CARD_ICON_COLOR = "#c8c9cc"

        self._section_header_labels: list[tuple[ft.Text, str]] = []

        def _section_card(icon: str, label_key: str, content: ft.Control,
                          trailing: ft.Control | None = None) -> ft.Container:
            _lbl = ft.Text(t(label_key), size=11, color=_TOGGLE_ON, weight=ft.FontWeight.W_700)
            self._section_header_labels.append((_lbl, label_key))
            header_controls: list[ft.Control] = [ft.Icon(icon, size=15, color=_CARD_ICON_COLOR), _lbl]
            if trailing is not None:
                header_controls.append(ft.Container(expand=True))
                header_controls.append(trailing)
            return ft.Container(
                content=ft.Column(
                    [
                        ft.Row(
                            header_controls,
                            spacing=6,
                            vertical_alignment=ft.CrossAxisAlignment.CENTER,
                        ),
                        content,
                    ],
                    spacing=0,
                    horizontal_alignment=ft.CrossAxisAlignment.STRETCH,
                ),
                bgcolor=_CARD_BG,
                border=ft.border.all(1, _CARD_BORDER),
                border_radius=10,
                padding=ft.padding.all(8),
                margin=ft.margin.symmetric(horizontal=6, vertical=3),
            )

        _preset_row = ft.Container(
            content=self._preset_tabs_row,
            padding=ft.padding.only(left=10, right=10, top=2, bottom=0),
        )
        # Both cards are ALWAYS built so the unified/separate layouts can swap
        # live (settings toggle) without rebuilding the sidebar. Unified view:
        # the voice card is titled "Translation", the Text Translation card is
        # hidden, and typed messages mirror the Voice "Translate from"
        # (partner's) language. When "Translate from" is Auto Detect there is
        # no concrete language to mirror, so the Text Translation card is
        # revealed for the user to pick the typed-output language. The options
        # gear lives on the voice card in both layouts (one control instance
        # can't be parented twice).
        _voice_key = ("dashboard.section.translation" if self._unified_translation
                      else "dashboard.section.voice_translation")
        self._text_section_card = _section_card(
            ft.Icons.CHAT_BUBBLE_OUTLINE, "dashboard.section.text_translation",
            self._lang_panel)
        self._voice_section_card = _section_card(
            ft.Icons.GRAPHIC_EQ, _voice_key,
            self._peer_panel,
            trailing=ft.Row(
                [self._build_lang_swap_btn()],
                spacing=2, tight=True,
            ))
        self._voice_section_lbl = self._section_header_labels[-1][0]
        self._preset_row_container = _preset_row
        self._apply_unified_target_sync()  # also sets text-card visibility
        if self._unified_translation:
            _cards = [self._voice_section_card, self._text_section_card]
        else:
            _cards = [self._text_section_card, self._voice_section_card]
        # r606/r607: TRANS merges with the translation section (user
        # mock) — the toggle row is the card's header and the language
        # panel flows directly inside (no inner bordered card, no
        # duplicate "Translation" title).
        self._trans_gd = ft.GestureDetector(
            content=self._row_trans,
            on_secondary_tap=self._on_trans_right_click)
        # flatten the voice card: TRANS above is its title now; keep the
        # header Row alive for its trailing swap button
        self._voice_section_card.bgcolor = None
        self._voice_section_card.border = None
        self._voice_section_card.margin = ft.margin.symmetric(
            horizontal=0, vertical=0)
        self._voice_section_card.padding = ft.padding.symmetric(
            horizontal=4, vertical=2)
        _vhdr = self._voice_section_card.content.controls[0]
        _vhdr.visible = False   # r608: swap moved beside "Your language"
        self._trans_card = ft.Container(
            content=ft.Column(
                [self._trans_gd, _preset_row, *_cards], spacing=0,
                horizontal_alignment=ft.CrossAxisAlignment.STRETCH),
            bgcolor=_CARD_BG,
            border=ft.border.all(1, _CARD_BORDER),
            border_radius=10,
            padding=ft.padding.all(4),
            margin=ft.margin.symmetric(horizontal=6, vertical=3),
        )
        self._middle_section = ft.Column(
            [self._trans_card],
            scroll=ft.ScrollMode.AUTO,
            expand=True,
            spacing=0,
        )
        # r607: MIC and PEER get the same bordered-card treatment as the
        # translation block (user mock); the source pill rides inside the
        # PEER card
        for _r in (self._row_stt, self._row_peer, self._row_trans):
            _r.bgcolor = _CARD_BG
            _r._base_bg = _CARD_BG
        self._peer_source_row.margin = ft.margin.only(
            left=8, right=8, top=2, bottom=4)

        def _toggle_card(*children):
            return ft.Container(
                content=ft.Column(
                    list(children), spacing=0,
                    horizontal_alignment=ft.CrossAxisAlignment.STRETCH),
                bgcolor=_CARD_BG, border=ft.border.all(1, _CARD_BORDER),
                border_radius=10, padding=ft.padding.all(4),
                margin=ft.margin.symmetric(horizontal=6, vertical=3))

        self._toggles_section = ft.Container(
            content=ft.Column(
                [
                    _toggle_card(ft.GestureDetector(
                        content=self._row_stt,
                        on_secondary_tap=self._on_stt_right_click)),
                    _toggle_card(
                        ft.GestureDetector(
                            content=self._row_peer,
                            on_secondary_tap=self._on_peer_right_click),
                        self._peer_source_row),
                ],
                spacing=0,
            ),
            padding=ft.padding.symmetric(horizontal=2, vertical=4),
        )
        self._full_div1 = ft.Divider(height=1, color=_DIVIDER, thickness=1)
        self._full_div2 = ft.Divider(height=1, color=_DIVIDER, thickness=1)
        self._sidebar_top_div = ft.Divider(height=1, color=_DIVIDER,
                                           thickness=1)
        # collapsed state: the IDENTICAL bare strip the Steam sidebar uses —
        # full-height click target, arrow centered mid-edge
        self._sidebar_expand_strip = ft.Container(
            visible=False, expand=True, alignment=ft.alignment.center,
            content=ft.Icon(ft.Icons.CHEVRON_RIGHT, size=16,
                            color=_TEXT_FAINT),
            on_click=self._on_sidebar_collapse_click,
            tooltip=t("dashboard.tooltip.expand_sidebar"), ink=True)
        sidebar = ft.Container(
            content=ft.Column(
                [
                    self._sidebar_header,
                    self._sidebar_top_div,
                    self._toggles_section,
                    self._full_div1,
                    self._middle_section,
                    self._full_div2,
                    self._sidebar_nav_row,
                    self._mini_content,
                    self._sidebar_expand_strip,
                ],
                spacing=0,
                expand=True,
            ),
            bgcolor=_BG_SIDEBAR,
            width=220,
            expand=False,
        )
        self._sidebar_container = sidebar

        # ── Hidden display card (controller API compat — not shown in UI) ────
        self.display_card = DisplayCard(
            on_submit=self._on_submit,
            on_input_focus_change=self._set_message_input_focused,
        )
        self.display_card.visible = False

        # ── Status notice strip (shown when there's a notice) ────────────────
        self.on_request_stt_download: object = None  # callback() → triggers model download
        self._notice_text_ctrl = ft.Text("", size=12, color=_TOGGLE_WARNING, expand=True)
        self._notice_download_btn = ft.Container(
            content=ft.Row(
                [
                    ft.Icon(ft.Icons.DOWNLOAD, size=12, color="#ffffff"),
                    ft.Text(t("dashboard.download"), size=11, color="#ffffff", weight=ft.FontWeight.W_600),
                ],
                spacing=3,
                tight=True,
            ),
            bgcolor=_TOGGLE_ON,
            border_radius=4,
            padding=ft.padding.symmetric(horizontal=7, vertical=3),
            on_click=lambda _: self.on_request_stt_download() if callable(self.on_request_stt_download) else None,
            visible=False,
            tooltip=t("dashboard.tooltip.download_qwen"),
        )
        self._notice_close_btn = ft.IconButton(
            ft.Icons.CLOSE,
            icon_size=14,
            icon_color=_TEXT_FAINT,
            tooltip=t("dashboard.notice.dismiss"),
            on_click=self._on_notice_dismiss_click,
            width=24,
            height=24,
            style=ft.ButtonStyle(padding=ft.padding.all(0)),
            visible=False,
        )
        self._notice_strip = ft.Container(
            content=ft.Row(
                [
                    ft.Icon(ft.Icons.INFO_OUTLINE, size=14, color=_TOGGLE_WARNING),
                    self._notice_text_ctrl,
                    self._notice_download_btn,
                    self._notice_close_btn,
                ],
                spacing=6,
                vertical_alignment=ft.CrossAxisAlignment.CENTER,
            ),
            # Attached bar across the top of the chat box: solid background,
            # square corners, toned bottom border — part of the frame, not a
            # floating chip.
            bgcolor="#2b3032",
            border=ft.border.only(bottom=ft.BorderSide(1, ft.Colors.with_opacity(0.55, _TOGGLE_WARNING))),
            padding=ft.padding.symmetric(horizontal=10, vertical=6),
            visible=False,
        )

        # ── Chat log ─────────────────────────────────────────────────────────
        # A Column (NOT a virtualized ListView) so the wrapping SelectionArea can
        # drag-select text across multiple messages — ListView only realizes the
        # visible rows, which breaks cross-message selection. Capped by
        # CHAT_MAX_ENTRIES so the un-virtualized list stays small.
        # _chat_following: when True, new messages auto-scroll to the bottom. Set False
        # the moment the user scrolls up (see _on_chat_scroll) so a new message never
        # yanks them away from what they're reading; the floating jump button resumes it.
        self._chat_following = True
        self._chat_list_view = ft.Column(
            controls=self._chat_entries,
            expand=True,
            spacing=2,
            scroll=ft.ScrollMode.AUTO,
            # auto_scroll=False: following is controlled manually based on scroll position
            # (auto_scroll=True would force every new message to the bottom, interrupting
            # the user mid-read).
            auto_scroll=False,
            on_scroll=self._on_chat_scroll,
            # Stretch entries to full width (a plain Column otherwise shrinks each row to
            # its content — the narrow-box "bad theme" regression vs the old ListView).
            horizontal_alignment=ft.CrossAxisAlignment.STRETCH,
        )
        self._chat_clear_button = ft.TextButton(
            t("dashboard.clear") if t("dashboard.clear") != "dashboard.clear" else "Clear",
            style=ft.ButtonStyle(
                color={ft.ControlState.DEFAULT: _TEXT_FAINT, ft.ControlState.HOVERED: _TEXT_MUTED},
                overlay_color=ft.Colors.TRANSPARENT,
                padding=ft.padding.all(0),
            ),
            on_click=self._on_chat_clear,
        )
        _pill_border_off = ft.border.all(1, "#3a3b3f")
        _pill_border_on = ft.border.all(1, _TOGGLE_ON)
        _pill_border_peer = ft.border.all(1, _RECV_COLOR)
        # Filter button — default ON (matches _filter_peer_lang_active = True)
        self._filter_peer_btn = ft.Container(
            content=ft.Text(
                t("dashboard.button.target_langs_only"),
                size=9,
                color=_RECV_COLOR,
                weight=ft.FontWeight.W_600,
            ),
            on_click=self._on_chat_filter_peer_click,
            tooltip=t("dashboard.tooltip.filter_peer"),
            padding=ft.padding.symmetric(horizontal=7, vertical=3),
            border_radius=10,
            bgcolor="#2d1f33",
            border=_pill_border_peer,
        )
        self._overlay_header_text = ft.Text(
            t("dashboard.button.overlay"), size=9, color=_TEXT_FAINT, weight=ft.FontWeight.W_600,
        )
        # Small VR/Desktop indicator so it's obvious where the overlay renders — a
        # frequent source of "why can't I see it?" when it's in VR mode on desktop.
        self._overlay_mode_text = ft.Text(
            "", size=8, color=_TEXT_FAINT, weight=ft.FontWeight.W_700,
        )
        self._overlay_mode_chip = ft.Container(
            content=self._overlay_mode_text,
            padding=ft.padding.symmetric(horizontal=4, vertical=1),
            border_radius=5,
            bgcolor="#33343a",
            visible=False,
            margin=ft.margin.only(left=4),
        )
        self._overlay_lock_icon = ft.Icon(ft.Icons.LOCK_OPEN, size=11, color=_TEXT_FAINT)
        _overlay_divider = ft.Container(
            width=1, height=12,
            bgcolor="#4a4b4f",
        )
        self._overlay_main_tip_box = ft.Container(
            content=ft.Row(
                [self._overlay_header_text, self._overlay_mode_chip],
                spacing=0,
                tight=True,
                vertical_alignment=ft.CrossAxisAlignment.CENTER,
            ),
            on_click=self._on_overlay_click,
            tooltip=t("dashboard.overlay.tooltip"),
            padding=ft.padding.only(left=8, right=6, top=3, bottom=3),
        )
        self._static_tooltip_registry.append((self._overlay_main_tip_box, "dashboard.overlay.tooltip"))
        _overlay_left = ft.GestureDetector(
            content=self._overlay_main_tip_box,
            on_secondary_tap_down=self._on_overlay_right_click,
        )
        self._overlay_lock_side = ft.Container(
            content=self._overlay_lock_icon,
            on_click=self._on_overlay_lock_click,
            tooltip=t("dashboard.overlay.lock.unlocked"),
            padding=ft.padding.only(left=5, right=7, top=3, bottom=3),
        )
        self._overlay_header_btn = ft.Container(
            content=ft.Row(
                [_overlay_left, _overlay_divider, self._overlay_lock_side],
                spacing=0,
                vertical_alignment=ft.CrossAxisAlignment.CENTER,
                tight=True,
            ),
            border_radius=6,  # r635: square-ish like the Chat/Steam tab pills, not an oval
            bgcolor=ft.Colors.TRANSPARENT,
            border=_pill_border_off,
            padding=0,
        )
        self._chatbox_peer_btn = ft.Container(
            content=ft.Text(
                t("dashboard.button.loopback"),
                size=9,
                color=_TEXT_FAINT,
                weight=ft.FontWeight.W_600,
            ),
            on_click=self._on_chatbox_peer_btn_click,
            tooltip=t("dashboard.loopback.tooltip"),
            padding=ft.padding.symmetric(horizontal=7, vertical=3),
            border_radius=10,
            bgcolor=ft.Colors.TRANSPARENT,
            border=_pill_border_off,
        )
        self._static_tooltip_registry.append((self._chatbox_peer_btn, "dashboard.loopback.tooltip"))
        # ── OCR detection toggle (prototype) — red boxes around on-screen text ──
        self._ocr_btn = ft.Container(
            content=ft.Text("OCR", size=9, color=_TEXT_FAINT, weight=ft.FontWeight.W_600),
            on_click=self._on_ocr_btn_click,
            tooltip=t("dashboard.ocr.tooltip"),
            padding=ft.padding.symmetric(horizontal=7, vertical=3),
            border_radius=10,
            bgcolor=ft.Colors.TRANSPARENT,
            border=_pill_border_off,
        )
        self._vrc_mute_sync_btn = ft.Container(
            content=ft.Text(
                t("dashboard.button.mute_sync"),
                size=9,
                color=_TEXT_FAINT,
                weight=ft.FontWeight.W_600,
            ),
            on_click=self._on_vrc_mute_sync_click,
            tooltip=t("dashboard.mute_sync.tooltip.off"),
            padding=ft.padding.symmetric(horizontal=7, vertical=3),
            border_radius=10,
            bgcolor=ft.Colors.TRANSPARENT,
            border=_pill_border_off,
        )
        self._chat_header_label = ft.Text(t("dashboard.chat"), size=11, color=_TEXT_FAINT, weight=ft.FontWeight.W_500)
        # beta/steam-bridge (local only): tab strip — VRChat chat (default) and a
        # Steam chat, swapped in the body below.
        self._chat_tab = "vrc"
        self._steam_tab_unread = False  # r635: any open Steam chat has unread (tab goes orange)
        self._tab_vrc = ft.Container(
            content=ft.Text(t("dashboard.chat"), size=11, weight=ft.FontWeight.W_600, color=_TOGGLE_ON),
            padding=ft.padding.symmetric(horizontal=10, vertical=5), border_radius=6,
            bgcolor="#243447", on_click=lambda e: self._select_chat_tab("vrc"))
        self._tab_steam = ft.Container(
            content=ft.Text("Steam", size=11, weight=ft.FontWeight.W_600, color=_TEXT_FAINT),
            padding=ft.padding.symmetric(horizontal=10, vertical=5), border_radius=6,
            bgcolor=ft.Colors.TRANSPARENT, on_click=lambda e: self._select_chat_tab("steam"))
        # These header actions apply to the VRChat chat only — hidden on the
        # Steam tab (Mute Sync / Loopback / OCR / Overlay / Clear do nothing there).
        self._vrc_header_actions = ft.Row(
            [
                self._overlay_header_btn,
                ft.Container(width=4),
                ft.IconButton(ft.Icons.SETTINGS_OUTLINED, icon_size=17,
                              icon_color=_TEXT_FAINT,
                              tooltip=t("dashboard.chat_gear.tooltip",
                                        default="Chat display, clear & settings"),
                              on_click=lambda e: self._open_chat_gear_menu()),
            ],
            vertical_alignment=ft.CrossAxisAlignment.CENTER,
            spacing=0,
        )
        # The Steam language selector (English → 中文) lives up here in the tab bar,
        # far right, filled in after the Steam view is built (below). The Steam
        # friends column itself occupies the SIDEBAR SLOT (see _select_chat_tab),
        # so the tab strip is identical on both tabs — nothing extra in this row.
        self._steam_lang_slot = ft.Container(visible=False)
        self._steam_header_actions = ft.Row([
            ft.IconButton(ft.Icons.OPEN_IN_NEW, icon_size=16,
                          icon_color=_TEXT_FAINT,
                          tooltip=t("steam.popout_tip"),
                          on_click=lambda e: self._steam_header_popout()),
            ft.IconButton(ft.Icons.SETTINGS_OUTLINED, icon_size=17,
                          icon_color=_TEXT_FAINT,
                          tooltip=t("steam.settings_title"),
                          on_click=lambda e: self._steam_header_gear()),
        ], spacing=0, visible=False)
        self._tab_steam_wrap = ft.GestureDetector(
            content=self._tab_steam,
            on_secondary_tap_down=self._on_tab_steam_right)
        # the Steam friend tabs live on THIS bar when docked (a thin divider
        # plus breathing room so they don't read as a category label)
        self._steam_tabs_host = ft.Row(
            [], spacing=6, expand=True,
            vertical_alignment=ft.CrossAxisAlignment.CENTER)
        self._steam_tabs_wrap = ft.Container(
            visible=False, expand=20,   # dominant share vs the width-8 spacer
            clip_behavior=ft.ClipBehavior.HARD_EDGE,  # tabs can NEVER paint
            # over the popout/gear buttons, whatever the count
            # (two expand=True siblings would SPLIT the bar and clip the tabs)
            content=ft.Row([
                ft.Container(width=1, height=20, bgcolor=_DIVIDER,
                             margin=ft.margin.only(left=10)),
                self._steam_tabs_host,
            ], spacing=10, expand=True,
               vertical_alignment=ft.CrossAxisAlignment.CENTER))
        chat_header = ft.Row(
            [
                ft.GestureDetector(content=self._tab_vrc,
                                   on_secondary_tap_down=self._on_tab_vrc_right),
                ft.Container(width=4),
                self._tab_steam_wrap,
                self._steam_tabs_wrap,
                ft.Container(expand=True, width=8),
                self._vrc_header_actions,
                self._steam_lang_slot,
                self._steam_header_actions,
            ],
            vertical_alignment=ft.CrossAxisAlignment.CENTER,
            spacing=0,
        )
        self._chat_header_row = chat_header  # r636: targeted tab-switch updates
        # Floating "jump to latest" button (Discord-style), shown only when the user has
        # scrolled up. Clicking it returns to the newest message and resumes following.
        self._chat_jump_btn = ft.Container(
            content=ft.Icon(ft.Icons.KEYBOARD_DOUBLE_ARROW_DOWN_ROUNDED, size=18, color="#e8e8e8"),
            width=32,
            height=32,
            border_radius=16,
            bgcolor="#3a3b3e",
            border=ft.border.all(1, "#55565a"),
            alignment=ft.alignment.center,
            on_click=self._on_jump_to_latest,
            tooltip=t("dashboard.jump_latest") if t("dashboard.jump_latest") != "dashboard.jump_latest" else "Jump to latest",
            visible=False,
        )
        # ── Find in chat (r371) ──────────────────────────────────────────────
        # Hidden until Ctrl+F. A strip at the top of the box rather than a
        # floating panel, so it can never cover the messages being searched.
        self._find_buttons: list = []

        def _find_btn(icon, handler, key: str) -> ft.IconButton:
            label = t(key)
            button = ft.IconButton(
                icon=icon,
                icon_size=18,
                icon_color=_TEXT_MUTED,
                width=30,
                height=30,
                tooltip=label if label != key else None,
                on_click=handler,
                style=ft.ButtonStyle(padding=ft.padding.all(0)),
            )
            # r377: kept so apply_locale can re-translate the tooltip.
            self._find_buttons.append((button, key))
            return button

        _find_hint = t("dashboard.find.hint")
        self._find_field = ft.TextField(
            hint_text=_find_hint if _find_hint != "dashboard.find.hint" else "Find in chat",
            dense=True,
            expand=True,
            text_size=13,
            color=_TEXT_PRIMARY,
            hint_style=ft.TextStyle(size=13, color=_TEXT_FAINT),
            # No box of its own: the panel is the frame, the way a browser's is.
            border=ft.InputBorder.NONE,
            cursor_color=_TOGGLE_ON,
            # r374: no fixed height, and told explicitly to centre. A fixed
            # height plus vertical padding left Flutter no room to centre the
            # text inside the field, so it pinned it to the top and the typed
            # word sat above the chevrons instead of level with them.
            text_vertical_align=ft.VerticalAlignment.CENTER,
            content_padding=ft.padding.symmetric(horizontal=0, vertical=8),
            on_change=self._on_find_query_change,
            on_submit=self._on_find_submit,
            on_blur=self._on_find_field_blur,
        )
        self._find_count = ft.Text(
            # Numbers only. "No results" did not fit and rendered as "No resul",
            # and it would overflow differently in every language — a browser
            # shows 0/0 for the same reason.
            "", size=12, color=_TEXT_FAINT, width=46,
            text_align=ft.TextAlign.RIGHT, no_wrap=True,
        )
        find_panel = ft.Container(
            width=_FIND_BAR_WIDTH,
            # Opaque: it floats over the messages, so anything showing through
            # would read as a rendering fault rather than a panel.
            bgcolor="#33343a",
            border=ft.border.all(1, "#55565a"),
            border_radius=10,
            padding=ft.padding.only(left=12, right=6, top=7, bottom=7),
            shadow=ft.BoxShadow(
                color="#73000000",
                blur_radius=14,
                spread_radius=0,
                offset=ft.Offset(0, 4),
            ),
            content=ft.Row(
                [
                    self._find_field,
                    self._find_count,
                    ft.Container(
                        width=1, height=20, bgcolor="#4b4c4f",
                        margin=ft.margin.symmetric(horizontal=6),
                    ),
                    _find_btn(ft.Icons.KEYBOARD_ARROW_UP, self._on_find_prev,
                              "dashboard.find.prev"),
                    _find_btn(ft.Icons.KEYBOARD_ARROW_DOWN, self._on_find_next,
                              "dashboard.find.next"),
                    _find_btn(ft.Icons.CLOSE, self._on_find_close,
                              "dashboard.find.close"),
                ],
                spacing=0,
                tight=True,
                vertical_alignment=ft.CrossAxisAlignment.CENTER,
            ),
        )
        # r374: the slot spans the width and ALIGNS the panel to the top right.
        # r373 relied on Stack `right=`/`top=` to size and place it and got
        # neither — the panel stretched nearly the full chat width and sat on
        # the left. An aligned Container sizes its child to the child's own
        # width and puts it where told, whatever the Stack does underneath.
        # No `bottom`, so the slot is only as tall as the panel and cannot
        # swallow clicks on the messages beneath it.
        self._find_bar = ft.Container(
            visible=False,
            alignment=ft.alignment.top_right,
            padding=ft.padding.only(top=6, right=6, left=6),
            content=find_panel,
        )

        # The message list (SelectionArea enables free Copy/Select-all of log text) plus
        # the floating jump button, stacked so the button overlays the bottom-center.
        chat_box = ft.Container(
            content=ft.Column(
                [
                    # Notice banner is attached to the top edge of the chat box
                    # (full width, square corners, bottom border) — inside the
                    # box so it never pushes the chat header or panel around;
                    # only the messages reflow beneath it.
                    self._notice_strip,
                    ft.Container(
                        content=ft.Stack(
                            [
                                ft.Container(
                                    left=0, top=0, right=0, bottom=0,
                                    # No custom right-click here: Flutter's native
                                    # selection menu (Select all) can't be suppressed
                                    # or extended from Flet, so an app menu on the
                                    # same click doubles up.
                                    content=ft.SelectionArea(content=self._chat_list_view),
                                ),
                                ft.Container(
                                    left=0, right=0, bottom=6,
                                    alignment=ft.alignment.center,
                                    content=self._chat_jump_btn,
                                ),
                                # r373: pinned top-right and floating over the
                                # messages, like a browser's. Last in the stack
                                # so it draws above them, and outside the Column
                                # so opening it reflows nothing.
                                ft.Container(
                                    left=0, right=0, top=0,
                                    content=self._find_bar,
                                ),
                            ],
                            expand=True,
                        ),
                        padding=ft.padding.all(8),
                        expand=True,
                    ),
                ],
                spacing=0,
                expand=True,
                horizontal_alignment=ft.CrossAxisAlignment.STRETCH,
            ),
            expand=True,
            bgcolor=_BG_CHAT,
            border_radius=6,
            clip_behavior=ft.ClipBehavior.ANTI_ALIAS,
        )

        # ── Message input at bottom (VRCT style) ─────────────────────────────
        self._msg_input = ft.TextField(
            hint_text=t("display.input_hint"),
            border=ft.InputBorder.OUTLINE,
            border_color=_BORDER_INPUT,
            focused_border_color=_TOGGLE_ON,
            text_size=13,
            color=_TEXT_PRIMARY,
            hint_style=ft.TextStyle(color=_TEXT_FAINT, italic=True),
            expand=True,
            multiline=True,
            min_lines=2,
            max_lines=4,
            shift_enter=True,
            on_submit=self._on_msg_input_submit,
            on_focus=lambda _: self._set_message_input_focused(True),
            on_blur=lambda _: self._set_message_input_focused(False),
            bgcolor=_BG_INPUT,
            border_radius=8,
            content_padding=ft.padding.symmetric(horizontal=12, vertical=8),
        )
        self._pending_paste: list = []
        paste_strip = self._build_paste_strip()
        input_row = ft.Container(
            content=ft.Row(
                [
                    self._msg_input,
                    ft.IconButton(
                        ft.Icons.SEND_ROUNDED,
                        icon_size=18,
                        icon_color=_TOGGLE_ON,
                        on_click=self._on_send_btn_click,
                        style=ft.ButtonStyle(
                            overlay_color=ft.Colors.TRANSPARENT,
                            padding=ft.padding.all(8),
                        ),
                    ),
                ],
                spacing=6,
                vertical_alignment=ft.CrossAxisAlignment.CENTER,
            ),
            padding=ft.padding.symmetric(horizontal=8, vertical=6),
            bgcolor=_BG_MAIN,
        )
        # pasted-image thumbnails sit directly above the composer
        input_row = ft.Column([paste_strip, input_row], spacing=0, tight=True)

        # ── Right panel ──────────────────────────────────────────────────────
        # beta/steam-bridge: the VRChat chat (chat_box + input) and the Steam
        # chat share the body below the tab strip; the tabs swap which is shown.
        self._vrc_chat_body = ft.Column(
            [
                chat_box,
                ft.Divider(height=1, color=_DIVIDER, thickness=1),
                input_row,
            ],
            spacing=4, expand=True,
            horizontal_alignment=ft.CrossAxisAlignment.STRETCH,
        )
        try:
            from puripuly_heart.ui.views.steam_bridge import (
                SteamBridgeView, steam_module_installed)
            if steam_module_installed():
                self._steam_view = SteamBridgeView()
            else:
                # Optional module (like OCR): no helper on disk -> no Steam tab.
                # HIDE THE WRAPPER, not just the chip — a visible
                # GestureDetector with a hidden child blanked the whole right
                # panel for fresh installs.
                self._steam_view = ft.Container()
                self._tab_steam.visible = False
                self._tab_steam_wrap.visible = False
        except Exception:
            self._steam_view = ft.Container()
            self._tab_steam.visible = False
            self._tab_steam_wrap.visible = False
        # Both chat bodies live PERMANENTLY in this Stack from construction.
        # Building it lazily on the first Steam switch REPARENTED the live
        # VRC chat tree, after which its incremental updates (new log
        # entries, entry-box clears, jump button) silently stopped painting
        # until something forced a full re-render.
        self._vrc_wrap = ft.Container(
            content=self._vrc_chat_body,
            left=0, top=0, right=0, bottom=0)
        self._steam_wrap = ft.Container(
            content=None, left=0, top=0, right=0, bottom=0,
            opacity=0, offset=ft.Offset(-2, 0))
        self._chat_stack = ft.Stack([self._vrc_wrap, self._steam_wrap],
                                    expand=True)
        self._chat_body = ft.Container(content=self._chat_stack, expand=True)
        right_panel = ft.Container(
            content=ft.Column(
                [
                    chat_header,
                    self._chat_body,
                ],
                spacing=4,
                expand=True,
                # STRETCH so the chat box fills the FULL width even when empty. Without
                # it the column left-aligns children at their content width, so the empty
                # chat box collapsed to a narrow left strip (the "black bar") and only
                # widened once a message made its content wide — which also meant
                # right-click/selection only worked inside that strip.
                horizontal_alignment=ft.CrossAxisAlignment.STRETCH,
            ),
            expand=True,
            bgcolor=_BG_MAIN,
            padding=ft.padding.symmetric(horizontal=10, vertical=8),
        )
        self._right_panel = right_panel

        self._app_sidebar = sidebar
        with contextlib.suppress(Exception):
            if hasattr(self._steam_view, "on_toggle_sidebar"):
                self._steam_view.on_toggle_sidebar = self._toggle_app_sidebar
            if hasattr(self._steam_view, "on_module_state"):
                self._steam_view.on_module_state = self._set_steam_chip_active
                with contextlib.suppress(Exception):
                    self._set_steam_chip_active(bool(self._steam_view._module_on))
            if hasattr(self._steam_view, "on_unread_change"):
                # r635: the Steam tab turns orange while a message waits behind Chat
                self._steam_view.on_unread_change = self._set_steam_tab_unread
        self.controls = [sidebar, right_panel]

    def _steam_header_popout(self) -> None:
        with contextlib.suppress(Exception):
            sv = self._steam_view
            if callable(sv.on_popout):
                sv.on_popout()

    def _steam_header_gear(self) -> None:
        with contextlib.suppress(Exception):
            self._steam_view._toggle_settings()

    def _steam_header_power(self) -> None:
        """Power button: jump to the module page (Turn off while running, the
        Turn on screen while off)."""
        with contextlib.suppress(Exception):
            sv = self._steam_view
            sv._show_state_overlay("idle" if sv._module_on else "off")

    def _set_steam_chip_active(self, active: bool) -> None:
        """Grey the Steam tab chip while the module is off — it stays clickable
        (that's where the Turn on screen lives), it just reads inactive."""
        with contextlib.suppress(Exception):
            self._tab_steam.opacity = 1.0 if active else 0.45
            self._tab_steam.update()

    def _steam_tab_label_color(self) -> str:
        """r635: Steam tab label — ON while it is the selected tab, the app's
        orange while a Steam message is waiting behind the Chat tab, faint
        otherwise."""
        if getattr(self, "_chat_tab", None) == "steam":
            return _TOGGLE_ON
        if getattr(self, "_steam_tab_unread", False):
            return _TOGGLE_WARNING
        return _TEXT_FAINT

    def _set_steam_tab_unread(self, flag: bool) -> None:
        """Steam view callback (on_unread_change): remember the flag and
        recolour the tab. Normally reached from the page loop; a worker
        caller is hopped there first (single-writer rule)."""
        with contextlib.suppress(Exception):
            if self._ui_hop(self._set_steam_tab_unread, flag):
                return
            self._steam_tab_unread = bool(flag)
            self._tab_steam.content.color = self._steam_tab_label_color()
            if self._tab_steam.page is not None:
                self._tab_steam.update()

    def _toggle_app_sidebar(self) -> None:
        """Show/hide the app's left sidebar (the Steam friends column lives in its
        own slot now, so this simply toggles the MIC/PEER/TRANS sidebar)."""
        with contextlib.suppress(Exception):
            self._app_sidebar.visible = not self._app_sidebar.visible
            self.update()

    def _on_tab_vrc_right(self, e) -> None:
        x, y = self._tap_xy(e)
        off = bool(getattr(self, "_chat_module_off", False))
        label = (t("dashboard.tab_menu.chat_on", default="Turn chat back on")
                 if off else
                 t("dashboard.tab_menu.chat_off", default="Turn chat off"))
        self._open_context_menu(x, y, [(label, None, self._on_chat_power)])

    def _on_tab_steam_right(self, e) -> None:
        x, y = self._tap_xy(e)
        sv = self._steam_view
        module_on = bool(getattr(sv, "_module_on", True))
        items: list = []
        if module_on:
            def _off() -> None:
                with contextlib.suppress(Exception):
                    sv._module_off()
                self._set_steam_chip_active(False)

            def _sign_out() -> None:
                with contextlib.suppress(Exception):
                    self.page.run_task(sv._cmd, {"cmd": "signout"})

            items.append((t("dashboard.tab_menu.steam_off",
                            default="Turn Steam module off"), None, _off))
            items.append((t("dashboard.tab_menu.steam_signout",
                            default="Sign out of Steam"), None, _sign_out))
        else:
            def _on() -> None:
                with contextlib.suppress(Exception):
                    sv._module_on = True
                    sv._save_prefs()
                    if callable(sv.on_module_state):
                        sv.on_module_state(True)
                    sv._hide_state_overlay()
                self._set_steam_chip_active(True)

            items.append((t("dashboard.tab_menu.steam_on",
                            default="Turn Steam module on"), None, _on))
        self._open_context_menu(x, y, items)

    # ── beta/steam-bridge: chat tab strip (VRChat | Steam) ───────────────────
    def _on_steam_friends_collapse(self, collapsed: bool) -> None:
        if self._ui_hop(self._on_steam_friends_collapse_now, collapsed):
            return
        self._on_steam_friends_collapse_now(collapsed)

    def _on_steam_friends_collapse_now(self, collapsed: bool) -> None:
        # rail mode, mirroring the Chat sidebar: slim strip that keeps the
        # single arrow so it can always expand back
        with contextlib.suppress(Exception):
            self._apply_steam_friends_collapse(collapsed)
            if getattr(self, "_chat_tab", "") == "steam":
                # r636: everything that changed lives inside the sidebar
                # slot - no whole-dashboard walk for a 22px/220px flip
                self._steam_side.update()

    def _apply_steam_friends_collapse(self, collapsed: bool) -> None:
        # r636: split from the handler so the tab switch can fold the same
        # state into its one batched update instead of a second self.update()
        # collapsed = a bare 22px edge strip: no brand, no divider, no
        # friends — just the view's full-height centered-arrow strip
        self._steam_side.width = 22 if collapsed else 220
        self._steam_brand_box.visible = not collapsed
        _dv = getattr(self, "_steam_side_div", None)
        if _dv is not None:
            _dv.visible = not collapsed

    def _set_steam_tab_hidden(self, hidden: bool) -> None:
        # while the chat lives in its own window the tab chip disappears
        # entirely; it comes back when that window closes (unless the module
        # itself is off, which owns the chip's visibility then)
        with contextlib.suppress(Exception):
            show = (not hidden) and bool(
                getattr(self._steam_view, "_module_on", True))
            self._tab_steam.visible = show
            self._tab_steam_wrap.visible = show
            if hidden:
                self._steam_tabs_wrap.visible = False
            # r636: the chip, its wrapper and the tabs strip all sit in the
            # header Row - update that, not the whole dashboard
            self._safe_update(self._chat_header_row)

    def _focus_steam_popout(self) -> None:
        with contextlib.suppress(Exception):
            import ctypes
            u32 = ctypes.windll.user32
            hwnd = u32.FindWindowW(None, "Steam Chat \u2014 PuriPulyHeart+")
            if hwnd:
                if u32.IsIconic(hwnd):
                    u32.ShowWindow(hwnd, 9)     # SW_RESTORE
                u32.SetForegroundWindow(hwnd)

    def _ui_hop(self, fn, *a) -> bool:
        """Reschedule fn onto the page event loop when called from a worker
        thread (single-writer rule — see steam_bridge._on_ui_thread).
        Returns True when rescheduled."""
        pg = self.page
        loop = getattr(pg, "loop", None) if pg else None
        if loop is None or not loop.is_running():
            return False
        try:
            if asyncio.get_running_loop() is loop:
                return False
        except RuntimeError:
            pass

        async def _hop():
            fn(*a)
        pg.run_task(_hop)
        return True

    def _update_together(self, *controls) -> None:
        """r636: one page.update(*controls) for several mounted controls, so
        the pieces of a pane flip (Stack opacity/offset, tab chips, sidebar
        slots) reach Flutter in the same frame - a control-by-control series
        can paint half-flipped. Unmounted controls (and None) are skipped."""
        live = [c for c in controls
                if c is not None and getattr(c, "page", None) is not None]
        if not live:
            return
        with contextlib.suppress(Exception):
            live[0].page.update(*live)

    def _select_chat_tab(self, which: str) -> None:
        # the whole pane flip mutates mounted trees — event loop only
        if self._ui_hop(self._select_chat_tab_now, which):
            return
        self._select_chat_tab_now(which)

    def _select_chat_tab_now(self, which: str) -> None:
        if which == "steam":
            _sv = getattr(self, "_steam_view", None)
            if _sv is not None and getattr(_sv, "_popped_out", False):
                # the chat lives in its own window — focus THAT instead of
                # switching this pane to the empty popped placeholder
                self._focus_steam_popout()
                return
        if (which != "steam" and getattr(self, "_chat_tab", None) == "steam"
                and hasattr(self, "_steam_view")):
            # Snapshot the Steam view's live scroll state BEFORE the pane swap
            # unmounts its list — teardown fires scroll events with bogus
            # positions that used to overwrite the remembered spot.
            with contextlib.suppress(Exception):
                self._steam_view.deactivate()
        self._chat_tab = which
        on, off = _TOGGLE_ON, _TEXT_FAINT
        self._tab_vrc.content.color = on if which == "vrc" else off
        self._tab_vrc.bgcolor = "#243447" if which == "vrc" else ft.Colors.TRANSPARENT
        # r635: recomputed on every switch — orange again when leaving Steam with unread left
        self._tab_steam.content.color = self._steam_tab_label_color()
        self._tab_steam.bgcolor = "#243447" if which == "steam" else ft.Colors.TRANSPARENT
        # The Stack is built at construction (see _chat_body) so nothing is
        # ever reparented; the inactive pane is hidden with opacity 0 and
        # shoved off-viewport (hit-tests follow the offset, so it can't eat
        # clicks) while staying mounted — its scroll position never moves.
        # Only the Steam view itself mounts lazily, on its first select.
        if which == "steam" and self._steam_wrap.content is None:
            self._steam_wrap.content = self._steam_view
            self._steam_view.on_friends_collapse = self._on_steam_friends_collapse
            self._steam_view.external_tab_strip = self._steam_tabs_host
        _steam_on = which == "steam"
        self._steam_wrap.opacity = 1 if _steam_on else 0
        self._steam_wrap.offset = (ft.Offset(0, 0) if _steam_on
                                   else ft.Offset(-2, 0))
        self._vrc_wrap.opacity = 0 if _steam_on else 1
        self._vrc_wrap.offset = (ft.Offset(-2, 0) if _steam_on
                                 else ft.Offset(0, 0))
        # VRChat-only header actions don't apply to the Steam tab.
        with contextlib.suppress(Exception):
            self._vrc_header_actions.visible = (which != "steam")
        with contextlib.suppress(Exception):
            self._steam_header_actions.visible = (which == "steam")
        # The Steam friends column occupies the SIDEBAR SLOT — a full-height column
        # in the app sidebar's exact place (same 220px width, brand header at the
        # very top, divider, then the friends list) — true Chat-tab parity: nothing
        # shifts, no floating strip, no grey bands.
        _side_inserted = False  # r636: only that first insert needs the Row itself
        if not hasattr(self, "_steam_side"):
            with contextlib.suppress(Exception):
                lp = self._steam_view.detach_left_panel()
                self._steam_brand_title = ft.Text(
                    "PuriPulyHeart+", size=14, weight=ft.FontWeight.BOLD,
                    color=_TOGGLE_ON)
                self._steam_brand_tag = ft.Text(_BUILD_TAG, size=10,
                                                color=_TEXT_FAINT)
                self._steam_collapse_icon = ft.Icon(
                    ft.Icons.CHEVRON_LEFT, size=16, color=_TEXT_FAINT)
                self._steam_collapse_btn = _steam_collapse_btn = ft.Container(
                    content=self._steam_collapse_icon,
                    on_click=lambda e: self._steam_view._on_friends_toggle(),
                    tooltip=t("dashboard.tooltip.collapse_sidebar"),
                    padding=ft.padding.all(4), border_radius=4,
                    on_hover=lambda e: (
                        setattr(e.control, "bgcolor",
                                "#3f4044" if e.data == "true"
                                else ft.Colors.TRANSPARENT)
                        or (e.control.update() if e.control.page else None)))
                self._steam_brand_spacer = ft.Container(expand=True)
                self._steam_brand_row = ft.Row([
                    ft.GestureDetector(
                        # EXACT clone of the Chat header's title button — the
                        # inner (4,2) padded container is what keeps the two
                        # tabs' collapse arrows pixel-aligned
                        content=ft.Container(
                            content=ft.Row(
                                [self._steam_brand_title,
                                 self._steam_brand_tag],
                                spacing=6, tight=True,
                                vertical_alignment=ft.CrossAxisAlignment.CENTER),
                            padding=ft.padding.symmetric(horizontal=4,
                                                         vertical=2),
                            border_radius=4,
                            tooltip=t("dashboard.tooltip.title_menu"),
                            on_hover=lambda e: (
                                setattr(e.control, "bgcolor",
                                        "#3f4044" if e.data == "true"
                                        else ft.Colors.TRANSPARENT)
                                or (e.control.update()
                                    if e.control.page else None))),
                        on_tap_down=self._on_title_menu_tap,
                        mouse_cursor=ft.MouseCursor.CLICK),
                    self._steam_brand_spacer,
                    _steam_collapse_btn,
                ], spacing=6,
                   vertical_alignment=ft.CrossAxisAlignment.CENTER)
                self._steam_brand_box = brand = ft.Container(
                    content=self._steam_brand_row,
                    padding=ft.padding.symmetric(horizontal=16, vertical=10))
                self._steam_side_capture = ft.Container(
                    visible=False, left=0, top=0, right=0, bottom=0,
                    on_click=lambda e: self._steam_side_capture_tap())
                self._steam_side = ft.Container(
                    width=220, visible=False, bgcolor="#26272a",
                    content=ft.Stack(
                        [ft.Column(
                            [brand,
                             (lambda _dv: (setattr(self, "_steam_side_div", _dv) or _dv))(
                                 ft.Divider(height=1, color=_DIVIDER, thickness=1)),
                             lp],
                            spacing=0, expand=True,
                            horizontal_alignment=ft.CrossAxisAlignment.STRETCH),
                         self._steam_side_capture], expand=True))
                self.controls.insert(self.controls.index(self._app_sidebar) + 1,
                                     self._steam_side)
                _side_inserted = True
                self._steam_view.on_modal_change = self._set_steam_modal
        with contextlib.suppress(Exception):
            self._app_sidebar.visible = (which != "steam")
        with contextlib.suppress(Exception):
            self._steam_tabs_wrap.visible = (which == "steam")
            if which == "steam":
                self._steam_view._rebuild_tabs()
        with contextlib.suppress(Exception):
            self._steam_side.visible = (which == "steam")
        if which == "steam":
            with contextlib.suppress(Exception):
                # r636: state only - the batched update below carries it
                # (the handler's own update would flip the sidebar a frame
                # ahead of the Stack)
                self._apply_steam_friends_collapse(bool(getattr(
                    self._steam_view, "_friends_collapsed", False)))
        # Update FIRST so the Steam view is mounted (its .page is set) BEFORE
        # activate() runs — otherwise activate can't schedule the connect and it
        # sits on "connecting" forever.
        # r636: targeted instead of self.update() (the whole dashboard, ~2k
        # controls). One batched page.update so the Stack's opacity/offset
        # flips, the tab chips, the header actions and both sidebar slots land
        # in the same frame. The very first Steam select inserted _steam_side
        # into THIS Row's children, so that one still needs the Row itself.
        with contextlib.suppress(Exception):
            if _side_inserted:
                self.update()
            else:
                self._update_together(
                    self._chat_header_row, self._chat_stack,
                    self._app_sidebar, getattr(self, "_steam_side", None))
        if which == "steam":
            with contextlib.suppress(Exception):
                self._steam_view.activate()
        elif getattr(self, "_chat_following", True):
            # The pane swap re-mounts the chat Column and Flet resets its
            # scroll to the top. If the user was at the bottom before leaving,
            # put them back — two staggered jumps because the re-mounted list
            # may not have laid out yet on the first frame.
            async def _restore_follow() -> None:
                for delay in (0.06, 0.3):
                    await asyncio.sleep(delay)
                    lv = self._chat_list_view
                    if lv is None or not lv.page:
                        continue
                    with contextlib.suppress(Exception):
                        lv.scroll_to(offset=-1, duration=0)
                self._chat_following = True
                self._set_chat_jump_visible(False)
            with contextlib.suppress(Exception):
                if self.page:
                    self.page.run_task(_restore_follow)

    def _steam_side_capture_tap(self) -> None:
        # a tap on the friends column while the image viewer is open closes it
        with contextlib.suppress(Exception):
            self._steam_view._close_viewer()

    def _set_steam_modal(self, on: bool) -> None:
        cap = getattr(self, "_steam_side_capture", None)
        if cap is None:
            return
        cap.visible = bool(on)
        with contextlib.suppress(Exception):
            cap.update()

    # ── Sidebar nav ──────────────────────────────────────────────────────────

    def _on_sidebar_nav_click(self, idx: int) -> None:
        for i, ic in enumerate(self._sidebar_nav_icons):
            ic.color = _TOGGLE_ON if i == idx else _TEXT_FAINT
            try:
                ic.update()
            except Exception:
                pass
        if self.on_nav_change:
            self.on_nav_change(idx)

    def _on_sidebar_nav_hover(self, e, idx: int) -> None:
        container = e.control
        container.bgcolor = "#3f4044" if e.data == "true" else ft.Colors.TRANSPARENT
        try:
            container.update()
        except Exception:
            pass

    def _on_sidebar_collapse_click(self, e=None) -> None:
        self._sidebar_collapsed = not self._sidebar_collapsed
        collapsed = self._sidebar_collapsed

        # Arrow direction
        self._collapse_icon.name = ft.Icons.CHEVRON_RIGHT if collapsed else ft.Icons.CHEVRON_LEFT
        self._collapse_btn_ctrl.tooltip = (
            t("dashboard.tooltip.expand_sidebar")
            if collapsed
            else t("dashboard.tooltip.collapse_sidebar")
        )

        # Header: hide title text when collapsed, center the arrow
        self._sidebar_puri_text.visible = not collapsed
        self._sidebar_tag_text.visible = not collapsed
        self._sidebar_header_spacer.visible = not collapsed
        self._sidebar_header_row.alignment = (
            ft.MainAxisAlignment.CENTER if collapsed else ft.MainAxisAlignment.START
        )
        self._sidebar_header.padding = (
            ft.padding.symmetric(horizontal=4, vertical=14)
            if collapsed
            else ft.padding.symmetric(horizontal=16, vertical=14)
        )

        # Full content visibility
        self._toggles_section.visible = not collapsed
        self._full_div1.visible = not collapsed
        self._middle_section.visible = not collapsed
        self._full_div2.visible = not collapsed
        self._sidebar_nav_row.visible = not collapsed

        # Collapsed = the identical bare edge strip the Steam sidebar uses:
        # the header and its divider hide entirely; the dedicated full-height
        # strip with the centered arrow takes over (stretching the padded
        # header instead left the 16px icon clipped to a sliver in 22px).
        self._mini_content.visible = False
        self._sidebar_header.visible = not collapsed
        self._sidebar_top_div.visible = not collapsed
        self._sidebar_expand_strip.visible = collapsed

        # Width
        self._sidebar_container.width = 22 if collapsed else 220

        try:
            if self.page:
                self.page.update()
        except Exception:
            pass

    def set_sidebar_nav_selected(self, idx: int) -> None:
        for i, ic in enumerate(self._sidebar_nav_icons):
            ic.color = _TOGGLE_ON if i == idx else _TEXT_FAINT
            try:
                ic.update()
            except Exception:
                pass

    # ── Self-update button ───────────────────────────────────────────────────

    def _on_update_btn_click(self, _e) -> None:
        if self.on_update_click:
            self.on_update_click()

    def set_update_flow_state(self, state: str, progress: float, visible: bool,
                              tooltip: str) -> None:
        self._update_btn.set_flow(state, progress, visible, tooltip)
        self._mini_update_btn.set_flow(state, progress, visible, tooltip)

    # ── Toggle click handlers ────────────────────────────────────────────────

    def _on_stt_click(self, e):
        self._toggle_stt()

    def _on_peer_click(self, e):
        self._row_peer.set_loading(True)
        self._toggle_peer_translation()

    def _on_trans_click(self, e):
        self._toggle_translation()

    def _on_overlay_click(self, e):
        self._row_overlay.set_loading(True)
        self._toggle_overlay()

    def _toggle_overlay(self) -> None:
        # Debounce: a double-fired click event (two toggles ~200ms apart) soft-hid
        # and re-revealed the overlay — seen live as a "random restart" with the
        # active banner popping up mid-session. Humans re-click slower than this.
        import time as _time
        now = _time.monotonic()
        last = getattr(self, "_last_overlay_toggle_ts", 0.0)
        if now - last < 0.4:
            logger.info("[Dashboard] Overlay toggle debounced (%.0fms since last)",
                        (now - last) * 1000)
            return
        self._last_overlay_toggle_ts = now
        enabled = True
        if self._overlay_peer_contract is not None:
            enabled = not self._overlay_peer_contract.overlay.intent_enabled
        if self.on_toggle_overlay:
            self.on_toggle_overlay(enabled)

    def set_ocr_on(self, on: bool) -> None:
        """Set the OCR pill state programmatically (module download flow:
        revert the optimistic flip when the module is missing, light it up
        after the download completes and OCR actually starts)."""
        # r635: reached from a startup Timer thread — mutate the pill on the loop
        if self._ui_hop(functools.partial(self.set_ocr_on, on)):
            return
        self._ocr_on = bool(on)
        self._ocr_btn.border = ft.border.all(1, _TOGGLE_ON if on else "#3a3b3f")
        self._ocr_btn.content.color = _TOGGLE_ON if on else _TEXT_FAINT
        with contextlib.suppress(Exception):
            self._ocr_btn.update()

    def _on_ocr_btn_click(self, _e) -> None:
        # (Prototype) flip the OCR detection overlay on/off and reflect state in
        # the pill: teal border/text when active, faint when off.
        self._ocr_on = not self._ocr_on
        on = self._ocr_on
        self._save_ocr_pref("ocr_on", on)
        self._ocr_btn.border = ft.border.all(1, _TOGGLE_ON if on else "#3a3b3f")
        self._ocr_btn.content.color = _TOGGLE_ON if on else _TEXT_FAINT
        with contextlib.suppress(Exception):
            self._ocr_btn.update()
        if callable(self.on_toggle_ocr):
            self.on_toggle_ocr(on)

    def _on_ocr_right_click(self, e) -> None:
        # Styled like the overlay right-click menu: label left, ON/OFF pill
        # right, toggles apply in place (menu stays open).
        x, y = self._tap_xy(e)
        region_on = False
        if callable(self.on_ocr_region_state):
            with contextlib.suppress(Exception):
                region_on = bool(self.on_ocr_region_state())

        def _section_row(label: str, control, top: int = 4,
                         tooltip: str | None = None) -> ft.Container:
            _row = [ft.Text(label, size=11, color=_TEXT_MUTED)]
            if tooltip:
                _row.append(ft.Container(
                    content=ft.Icon(ft.Icons.INFO_OUTLINE, size=11,
                                    color=_TEXT_FAINT),
                    tooltip=tooltip,
                    padding=ft.padding.only(left=3),
                ))
            _row.append(ft.Container(expand=True))
            _row.append(control)
            return ft.Container(
                content=ft.Row(
                    _row, spacing=0,
                    vertical_alignment=ft.CrossAxisAlignment.CENTER,
                ),
                padding=ft.padding.only(left=10, right=10, top=top, bottom=2),
            )


        def _row_tt(key: str, control, top: int = 4) -> ft.Container:
            # Labeled row with an auto info tooltip from '<key>.tooltip'.
            return _section_row(t(key), control, top=top,
                                tooltip=t(key + ".tooltip"))

        def _guarded(fn, val):
            try:
                if callable(fn):
                    fn(val)
            except Exception:
                import logging

                logging.getLogger(__name__).exception(
                    "[OCR] menu toggle failed")

        def _bool_pill(initial: bool, on_change) -> ft.Container:
            state = [bool(initial)]
            lbl = ft.Text(
                t("settings.option.on") if state[0]
                else t("settings.option.off"),
                size=11,
                color=_TOGGLE_ON if state[0] else _TEXT_FAINT,
                weight=ft.FontWeight.W_600,
            )
            box = ft.Container(
                content=lbl,
                padding=ft.padding.symmetric(horizontal=8, vertical=4),
                border_radius=6,
                border=ft.border.all(1, _TOGGLE_ON if state[0] else "#3a3b3f"),
            )

            def _click(_ev, _s=state, _l=lbl, _b=box):
                _s[0] = not _s[0]
                _l.value = (t("settings.option.on") if _s[0]
                            else t("settings.option.off"))
                _l.color = _TOGGLE_ON if _s[0] else _TEXT_FAINT
                _b.border = ft.border.all(
                    1, _TOGGLE_ON if _s[0] else "#3a3b3f")
                with contextlib.suppress(Exception):
                    _l.update()
                    _b.update()
                _guarded(on_change, _s[0])

            box.on_click = _click
            return box

        # ── target window: summary button + inline radio expansion ──
        def _win_summary() -> str:
            return (self._ocr_window_title
                    or t("dashboard.ocr.menu.window.whole"))

        _win_btn_text = ft.Text(
            _win_summary(), size=11, color=_TOGGLE_ON,
            weight=ft.FontWeight.W_600, no_wrap=True,
            overflow=ft.TextOverflow.ELLIPSIS,
        )
        _win_btn = ft.Container(
            content=_win_btn_text,
            padding=ft.padding.symmetric(horizontal=8, vertical=4),
            border_radius=6,
            bgcolor="#1a2e2a",
            border=ft.border.all(1, _TOGGLE_ON),
            width=150,
        )
        def _open_win_picker(_ev) -> None:
            # A dozen open windows would push the popover off screen —
            # use the scrollable SettingsModal picker (same style as the
            # Mic/PEER provider right-clicks). The OCR menu STAYS OPEN
            # underneath; the modal layers above it.
            if not self.page:
                return
            titles: list[str] = []
            try:
                if callable(self.on_ocr_window_list):
                    titles = list(self.on_ocr_window_list() or [])
            except Exception:
                titles = []
            cur = self._ocr_window_title
            options = [
                OptionItem(value="",
                           label=t("dashboard.ocr.menu.window.whole"),
                           description="", disabled=False),
                OptionItem(value="VRChat", label="VRChat",
                           description="", disabled=False),
            ]
            for w in titles:
                if w != "VRChat":
                    options.append(OptionItem(value=w, label=w,
                                              description="",
                                              disabled=False))
            if cur and all(o.value != cur for o in options):
                options.append(OptionItem(value=cur, label=cur,
                                          description="", disabled=False))

            def _sel(value: str) -> None:
                self._ocr_window_title = value
                _win_btn_text.value = _win_summary()
                with contextlib.suppress(Exception):
                    _win_btn_text.update()
                _guarded(self.on_ocr_window_change, value)

            SettingsModal(self.page, t("dashboard.ocr.menu.window"),
                          options, _sel).open(cur)

        _win_btn.on_click = _open_win_picker

        def _on_bubbles(v: bool) -> None:
            self._ocr_bubbles_only = v
            if callable(self.on_ocr_bubbles_change):
                self.on_ocr_bubbles_change(v)

        def _on_foreign(v: bool) -> None:
            self._ocr_foreign_only = v
            if callable(self.on_ocr_foreign_change):
                self.on_ocr_foreign_change(v)

        def _on_names(v: bool) -> None:
            self._ocr_ignore_names = v
            if callable(self.on_ocr_ignore_names_change):
                self.on_ocr_ignore_names_change(v)

        def _on_pronouns(v: bool) -> None:
            self._ocr_ignore_pronouns = v
            if callable(self.on_ocr_ignore_pronouns_change):
                self.on_ocr_ignore_pronouns_change(v)

        def _on_translate(v: bool) -> None:
            self._ocr_translate = v
            if callable(self.on_ocr_translate_change):
                self.on_ocr_translate_change(v)

        def _on_prewarm(v: bool) -> None:
            self._ocr_prewarm = v
            if callable(self.on_ocr_prewarm_change):
                self.on_ocr_prewarm_change(v)

        def _on_log(v: bool) -> None:
            self.ocr_log_chat = v
            self._save_ocr_pref("log_chat", v)

        def _on_paste(v: bool) -> None:
            self.ocr_paste_chat = v
            self._save_ocr_pref("paste_chat", v)

        def _on_lock(_v: bool) -> None:
            if callable(self.on_ocr_region_toggle):
                self.on_ocr_region_toggle()

        def _on_set_region(_ev) -> None:
            _close = getattr(self, "_ocr_popover_close", None)
            if callable(_close):
                _close()
            try:
                self._set_ocr_region()
            except Exception:
                import logging

                logging.getLogger(__name__).exception(
                    "[OCR] region select failed")

        # ── OCR translation model — the FULL translator list (same as the
        # TRANS menu). Free web engines run inside the overlay; paid/LLM
        # models route through the app's provider stack (user's own keys,
        # spent only when the user picks one here).
        from puripuly_heart.config.settings import TranslationModel as _TM
        _svc_names = {
            "bing": "Bing", "google": "Google", "papago": "Papago",
            _TM.GEMMA4.value: "Gemma 4 26B",
            _TM.DEEPSEEK_V4_FLASH.value: "DeepSeek V4 Flash",
            _TM.DEEPSEEK_V4_PRO.value: "DeepSeek V4 Pro",
            _TM.GPT_6_LUNA.value: "GPT-6 Luna",
            _TM.GPT_61_SOL.value: "GPT-6.1 Sol",
            _TM.GEMINI_3_FLASH.value: "Gemini 3.8 Flash",
            _TM.GEMINI_31_FLASH_LITE.value: "Gemini 3.5 Flash-Lite",
            _TM.QWEN_35_PLUS.value: "Qwen 3.5 Plus",
            _TM.DEEPL.value: "DeepL",
            _TM.INDEX_TRANSLATE.value: "Index-Translate 35B A3B",
            _TM.GOOGLE_TRANSLATE.value: "Google Translate",
            _TM.LOCAL_LLM.value: "Local LLMs",
        }
        _svc_needs_key = {
            _TM.DEEPSEEK_V4_PRO.value, _TM.GPT_6_LUNA.value,
            _TM.GPT_61_SOL.value, _TM.GEMINI_3_FLASH.value,
            _TM.GEMINI_31_FLASH_LITE.value, _TM.QWEN_35_PLUS.value,
            _TM.DEEPL.value,
        }
        _svc_btn_text = ft.Text(
            _svc_names.get(self._ocr_xlat_service, "Bing"),
            size=11, color=_TOGGLE_ON, weight=ft.FontWeight.W_600,
            no_wrap=True, overflow=ft.TextOverflow.ELLIPSIS,
        )
        _svc_btn = ft.Container(
            content=_svc_btn_text,
            padding=ft.padding.symmetric(horizontal=8, vertical=4),
            border_radius=6,
            bgcolor="#1a2e2a",
            border=ft.border.all(1, _TOGGLE_ON),
        )

        def _open_svc_picker(_ev) -> None:
            if not self.page:
                return
            _has_key = getattr(self, "_translator_model_has_key", {})
            _free = {"bing", "google", "papago"}
            # Gated on a VERIFIED key like the main translator picker — key
            # entry lives in the cog Settings, not here.
            options = []
            for k, v in _svc_names.items():
                needs = (k in _svc_needs_key
                         and not _has_key.get(k, False))
                desc = ""
                if k in _free:
                    desc = t("settings_modal.free")
                elif needs:
                    desc = t("settings_modal.requires_api_key")
                options.append(OptionItem(value=k, label=v,
                                          description=desc,
                                          disabled=needs))
            options.sort(key=lambda o: o.disabled)

            def _sel(value: str) -> None:
                self._ocr_xlat_service = value
                _svc_btn_text.value = _svc_names.get(value, "Bing")
                with contextlib.suppress(Exception):
                    _svc_btn_text.update()
                self._save_ocr_pref("xlat_service", value)
                if callable(self.on_ocr_xlat_service_change):
                    _guarded(self.on_ocr_xlat_service_change, value)

            SettingsModal(self.page, t("dashboard.ocr.menu.xlat_model"),
                          options, _sel,
                          show_description=True).open(
                self._ocr_xlat_service)

        _svc_btn.on_click = _open_svc_picker

        set_btn = ft.Container(
            content=ft.Icon(ft.Icons.HIGHLIGHT_ALT, size=15,
                            color=_TEXT_PRIMARY),
            padding=ft.padding.symmetric(horizontal=8, vertical=3),
            border_radius=6,
            border=ft.border.all(1, "#3a3b3f"),
            on_click=_on_set_region,
        )
        lock_pill = _bool_pill(region_on, _on_lock)

        def _summary_btn(text_ctrl) -> ft.Container:
            return ft.Container(
                content=text_ctrl,
                padding=ft.padding.symmetric(horizontal=8, vertical=4),
                border_radius=6,
                bgcolor="#1a2e2a",
                border=ft.border.all(1, _TOGGLE_ON),
            )

        def _modal_row_btn(current_label: str, title: str,
                           options: list, pref_key: str,
                           label_of) -> ft.Container:
            btxt = ft.Text(current_label, size=11, color=_TOGGLE_ON,
                           weight=ft.FontWeight.W_600, no_wrap=True,
                           overflow=ft.TextOverflow.ELLIPSIS)
            btn = _summary_btn(btxt)

            def _open(_ev):
                if not self.page:
                    return
                cur = str(self._ocr_style.get(pref_key, ""))

                def _sel(value: str) -> None:
                    self._ocr_style[pref_key] = value
                    btxt.value = label_of(value)
                    with contextlib.suppress(Exception):
                        btxt.update()
                    if callable(self.on_ocr_style_change):
                        _guarded(lambda v: self.on_ocr_style_change(
                            pref_key, v), value)

                SettingsModal(self.page, title, options, _sel).open(cur)

            btn.on_click = _open
            return btn

        # ── output format (mirrors the chatbox Output Format options) ──
        _fmt_labels = {
            "orig_trans": t("dashboard.translit.fmt.orig_trans"),
            "orig_pinyin_trans": t("dashboard.translit.fmt.orig_read_trans",
                                   system=t("dashboard.translit.pinyin")),
            "pinyin_trans": t("dashboard.translit.fmt.read_trans",
                              system=t("dashboard.translit.pinyin")),
            "pinyin_only": t("dashboard.translit.fmt.read_only",
                             system=t("dashboard.translit.pinyin")),
            "trans_only": t("dashboard.translit.fmt.trans_only"),
        }
        fmt_btn = _modal_row_btn(
            _fmt_labels.get(self._ocr_style.get("ocr_format", "trans_only"),
                            _fmt_labels["trans_only"]),
            t("dashboard.ocr.menu.format"),
            [OptionItem(value=k, label=v, description="", disabled=False)
             for k, v in _fmt_labels.items()],
            "ocr_format", lambda v: _fmt_labels.get(v, v))

        # ── style sub-menu ──
        _color_opts = [
            ("#ff2020", t("dashboard.color.red")),
            ("#2dd4bf", t("dashboard.color.teal")),
            ("#ffffff", t("dashboard.color.white")),
            ("#ffd21e", t("dashboard.color.yellow")),
            ("#3b82f6", t("dashboard.color.blue")),
            ("#22c55e", t("dashboard.color.green")),
            ("#ff5df1", t("dashboard.color.magenta")),
            ("#ff8c00", t("dashboard.color.orange")),
            ("#14161a", t("dashboard.color.dark")),
            ("#000000", t("dashboard.color.black")),
        ]
        _alpha_labels = {"100": "100%", "75": "75%", "50": "50%",
                         "25": "25%",
                         "0": t("dashboard.ocr.opacity.none")}
        _place_labels = {"cover": t("dashboard.ocr.place.cover"),
                         "above": t("dashboard.ocr.place.above")}
        _font_labels = {
            "0": t("dashboard.ocr.font.auto"),
            "-1": t("dashboard.ocr.match_original"),
            "14": t("settings.overlay.desktop.size.option.small"),
            "18": t("settings.overlay.desktop.size.option.medium"),
            "24": t("settings.overlay.desktop.size.option.large"),
            "32": t("settings.overlay.desktop.size.option.xlarge"),
            "44": t("settings.overlay.desktop.size.option.xlarge") + " +",
        }

        def _mk_size_btn(pref_key: str, title: str,
                         labels: dict) -> ft.Container:
            """Size picker button: presets + a Custom... numeric dialog.
            Values are px strings; whatever isn't a preset shows 'N px'."""

            def _label_of(v) -> str:
                s = str(v)
                return labels.get(s, f"{s} px")

            btxt = ft.Text(
                _label_of(self._ocr_style.get(pref_key, 0)),
                size=11, color=_TOGGLE_ON, weight=ft.FontWeight.W_600,
                no_wrap=True, overflow=ft.TextOverflow.ELLIPSIS)
            btn = _summary_btn(btxt)

            def _apply(px: int) -> None:
                self._ocr_style[pref_key] = str(px)
                btxt.value = _label_of(px)
                with contextlib.suppress(Exception):
                    btxt.update()
                if callable(self.on_ocr_style_change):
                    _guarded(lambda v: self.on_ocr_style_change(
                        pref_key, v), px)

            def _ask_custom() -> None:
                cur = str(self._ocr_style.get(pref_key, 0))
                tf = ft.TextField(
                    value=cur if cur not in ("", "0", "-1") else "24",
                    width=110, autofocus=True, suffix_text="px",
                    keyboard_type=ft.KeyboardType.NUMBER)

                def _ok(_e) -> None:
                    try:
                        px = max(8, min(72, int(str(tf.value).strip())))
                    except Exception:
                        self.page.close(dlg)
                        return
                    self.page.close(dlg)
                    _apply(px)

                dlg = ft.AlertDialog(
                    title=ft.Text(title, size=14),
                    content=tf,
                    actions=[
                        ft.TextButton(t("common.cancel"),
                                      on_click=lambda _e:
                                      self.page.close(dlg)),
                        ft.TextButton("OK", on_click=_ok),
                    ])
                tf.on_submit = _ok
                self.page.open(dlg)

            def _open(_ev) -> None:
                if not self.page:
                    return
                opts = [OptionItem(value=k, label=v, description="",
                                   disabled=False)
                        for k, v in labels.items()]
                opts.append(OptionItem(
                    value="custom", label=t("dashboard.ocr.font.custom"),
                    description="", disabled=False))

                def _sel(value: str) -> None:
                    if value == "custom":
                        _ask_custom()
                        return
                    _apply(int(value))

                SettingsModal(self.page, title, opts, _sel).open(
                    str(self._ocr_style.get(pref_key, 0)))

            btn.on_click = _open
            return btn

        def _mk_font_btn() -> ft.Container:
            return _mk_size_btn("ocr_font_px",
                                t("dashboard.ocr.style.font"), _font_labels)

        _sub_size_labels = {
            "0": t("dashboard.ocr.size.inherit"),
            "14": t("settings.overlay.desktop.size.option.small"),
            "18": t("settings.overlay.desktop.size.option.medium"),
            "24": t("settings.overlay.desktop.size.option.large"),
            "32": t("settings.overlay.desktop.size.option.xlarge"),
        }

        def _color_name(v: str) -> str:
            for hexv, name in _color_opts:
                if hexv == v:
                    return name
            return v

        def _text_color_name(v: str) -> str:
            if v == "auto":
                return t("dashboard.ocr.match_original")
            return _color_name(v)

        def _mk_style_bool(pref_key: str,
                           default_on: bool = True) -> ft.Container:
            cur = str(self._ocr_style.get(
                pref_key, "1" if default_on else "0")) \
                not in ("0", "False", "false")

            def _cb(v: bool) -> None:
                self._ocr_style[pref_key] = "1" if v else "0"
                if callable(self.on_ocr_style_change):
                    _guarded(lambda vv: self.on_ocr_style_change(
                        pref_key, vv), 1 if v else 0)

            return _bool_pill(cur, _cb)

        def _mk_line_color_row(pref_key: str, title: str,
                               inherit_label: str) -> ft.Container:
            def _lbl(v) -> str:
                s = str(v)
                if s == "":
                    return inherit_label
                if s == "auto":
                    return t("dashboard.ocr.match_original")
                return _color_name(s)

            return _mk_row(title, _modal_row_btn(
                _lbl(self._ocr_style.get(pref_key, "")), title,
                [OptionItem(value="", label=inherit_label,
                            description="", disabled=False),
                 OptionItem(value="auto",
                            label=t("dashboard.ocr.match_original"),
                            description="", disabled=False)]
                + [OptionItem(value=h, label=nm, description="",
                              disabled=False) for h, nm in _color_opts],
                pref_key, _lbl))

        def _open_style_menu(_ev) -> None:
            rows = [
                _mk_row(t("dashboard.ocr.style.outline"),
                        _modal_row_btn(
                            _color_name(self._ocr_style.get(
                                "ocr_outline", "#ff2020")),
                            t("dashboard.ocr.style.outline"),
                            [OptionItem(value=h, label=n, description="",
                                        disabled=False)
                             for h, n in _color_opts],
                            "ocr_outline", _color_name), top=8),
                _mk_row(t("dashboard.ocr.style.background"),
                        _modal_row_btn(
                            _color_name(self._ocr_style.get(
                                "ocr_bg", "#14161a")),
                            t("dashboard.ocr.style.background"),
                            [OptionItem(value=h, label=n, description="",
                                        disabled=False)
                             for h, n in _color_opts],
                            "ocr_bg", _color_name)),
                _mk_row(t("dashboard.ocr.style.opacity"),
                        _modal_row_btn(
                            _alpha_labels.get(str(self._ocr_style.get(
                                "ocr_bg_alpha", 100)), "100%"),
                            t("dashboard.ocr.style.opacity"),
                            [OptionItem(value=k, label=v, description="",
                                        disabled=False)
                             for k, v in _alpha_labels.items()],
                            "ocr_bg_alpha",
                            lambda v: _alpha_labels.get(str(v), str(v)))),
                _mk_row(t("dashboard.ocr.style.text"),
                        _modal_row_btn(
                            _text_color_name(self._ocr_style.get(
                                "ocr_text", "#ffffff")),
                            t("dashboard.ocr.style.text"),
                            [OptionItem(value=h, label=n, description="",
                                        disabled=False)
                             for h, n in ([("auto", t(
                                 "dashboard.ocr.match_original"))]
                                 + _color_opts)],
                            "ocr_text", _text_color_name)),
                _mk_row(t("dashboard.ocr.style.placement"),
                        _modal_row_btn(
                            _place_labels.get(self._ocr_style.get(
                                "ocr_place", "cover"), ""),
                            t("dashboard.ocr.style.placement"),
                            [OptionItem(value=k, label=v, description="",
                                        disabled=False)
                             for k, v in _place_labels.items()],
                            "ocr_place",
                            lambda v: _place_labels.get(v, v))),
                _mk_row(t("dashboard.ocr.style.font"), _mk_font_btn()),
                _mk_row(t("dashboard.ocr.size.pinyin"),
                        _mk_size_btn("ocr_size_pinyin",
                                     t("dashboard.ocr.size.pinyin"),
                                     _sub_size_labels)),
                _mk_row(t("dashboard.ocr.size.trans"),
                        _mk_size_btn("ocr_size_trans",
                                     t("dashboard.ocr.size.trans"),
                                     _sub_size_labels)),
                _mk_row(t("dashboard.ocr.size.pronoun"),
                        _mk_size_btn("ocr_size_pronoun",
                                     t("dashboard.ocr.size.pronoun"),
                                     _sub_size_labels)),
                _mk_line_color_row("ocr_color_orig",
                                   t("dashboard.ocr.color.orig"),
                                   t("dashboard.ocr.color.inherit")),
                _mk_line_color_row("ocr_color_trans",
                                   t("dashboard.ocr.color.trans"),
                                   t("dashboard.ocr.color.inherit")),
                _mk_line_color_row("ocr_color_pinyin",
                                   t("dashboard.ocr.color.pinyin"),
                                   t("dashboard.ocr.color.default")),
                _mk_line_color_row("ocr_color_pronoun",
                                   t("dashboard.ocr.color.pronoun"),
                                   t("dashboard.ocr.color.inherit")),
                _mk_row(t("dashboard.ocr.pinyin.tones"),
                        _mk_style_bool("ocr_pinyin_tone")),
                _mk_row(t("dashboard.ocr.pinyin.group"),
                        _mk_style_bool("ocr_pinyin_group")),
                ft.Container(height=6),
            ]
            self._ocr_style_popover_close = self._open_popover_at(
                x + 40, y + 40,
                ft.Container(height=520.0, content=ft.Column(
                    rows, spacing=0, tight=True,
                    scroll=ft.ScrollMode.AUTO,
                    horizontal_alignment=ft.CrossAxisAlignment.STRETCH)),
                width=280.0, est_height=540.0)

        def _mk_row(label: str, control, top: int = 4) -> ft.Container:
            return _section_row(label, control, top)

        style_btn = ft.Container(
            content=ft.Icon(ft.Icons.PALETTE_OUTLINED, size=15,
                            color=_TEXT_PRIMARY),
            padding=ft.padding.symmetric(horizontal=8, vertical=3),
            border_radius=6,
            border=ft.border.all(1, "#3a3b3f"),
            on_click=_open_style_menu,
        )

        # ── scan activation: TWO independent bind recorders ──
        # Hold = scan while the combo is down; Toggle = a tap flips
        # persistent scanning. Either (or both) may be set; Esc clears.
        # (Legacy single-bind migration happens ONCE in __init__, keyed on
        # the config file — never here, where it re-ran per menu open.)

        # Recorder candidates: letters, digits, F-keys, NUMPAD, mouse 3/4/5.
        # Polled via GetAsyncKeyState — flet's keyboard events never see
        # mouse buttons and mangle numpad keys.
        _REC_VKS: dict[int, str] = {}
        for _c in range(ord("A"), ord("Z") + 1):
            _REC_VKS[_c] = chr(_c)
        for _c in range(ord("0"), ord("9") + 1):
            _REC_VKS[_c] = chr(_c)
        for _i in range(24):  # F1-F24
            _REC_VKS[0x70 + _i] = f"F{_i + 1}"
        for _i in range(10):
            _REC_VKS[0x60 + _i] = f"NUM{_i}"
        _REC_VKS.update({0x6A: "NUMMUL", 0x6B: "NUMADD", 0x6D: "NUMSUB",
                         0x6E: "NUMDEC", 0x6F: "NUMDIV",
                         0x04: "MOUSE3", 0x05: "MOUSE4", 0x06: "MOUSE5",
                         0x20: "SPACE", 0x09: "TAB", 0x0D: "ENTER",
                         0x08: "BACKSPACE",
                         0x26: "UP", 0x28: "DOWN", 0x25: "LEFT",
                         0x27: "RIGHT",
                         0x24: "HOME", 0x23: "END", 0x21: "PGUP",
                         0x22: "PGDN", 0x2D: "INS", 0x2E: "DEL",
                         0x13: "PAUSE", 0x91: "SCROLL",
                         0xBA: "SEMI", 0xBB: "EQUALS", 0xBC: "COMMA",
                         0xBD: "MINUS", 0xBE: "PERIOD", 0xBF: "SLASH",
                         0xC0: "GRAVE", 0xDB: "LBRACKET",
                         0xDC: "BACKSLASH", 0xDD: "RBRACKET",
                         0xDE: "QUOTE"})
        self._bind_btxts = {}

        def _mk_bind_recorder(pref_key: str) -> ft.Container:
            btxt = ft.Text(
                str(self._ocr_style.get(pref_key, "")) or "—",
                size=11, color=_TOGGLE_ON, weight=ft.FontWeight.W_600,
                no_wrap=True, overflow=ft.TextOverflow.ELLIPSIS,
            )
            btn = _summary_btn(btxt)
            self._bind_btxts[pref_key] = btxt

            def _finish(combo: str) -> None:
                # One combo can't drive two mechanisms: recording a bind
                # already on ANY other slot steals it (clears it there).
                _all_keys = ("scan_bind", "scan_bind_toggle",
                             "unfiltered_bind", "unfiltered_bind_toggle")
                if combo:
                    for other in _all_keys:
                        if other == pref_key:
                            continue
                        if str(self._ocr_style.get(other, "")) == combo:
                            self._ocr_style[other] = ""
                            ob = self._bind_btxts.get(other)
                            if ob is not None:
                                ob.value = "—"
                                with contextlib.suppress(Exception):
                                    ob.update()
                self._ocr_style[pref_key] = combo
                btxt.value = combo or "—"
                with contextlib.suppress(Exception):
                    btxt.update()
                if callable(self.on_ocr_style_change):
                    # Write ALL bind keys: scan_bind_toggle presence flips
                    # the overlay to dual-bind config (ends the legacy
                    # scan_mode migration), and steals must persist too.
                    for k2 in _all_keys:
                        _guarded(lambda v, kk=k2:
                                 self.on_ocr_style_change(kk, v),
                                 str(self._ocr_style.get(k2, "")))

            def _record(_ev) -> None:
                if not self.page:
                    return
                btxt.value = "..."
                with contextlib.suppress(Exception):
                    btxt.update()
                gen = getattr(self, "_bind_rec_gen", 0) + 1
                self._bind_rec_gen = gen

                async def _poll() -> None:
                    import asyncio
                    import ctypes
                    import time as _time
                    u32 = ctypes.windll.user32
                    deadline = _time.monotonic() + 15.0
                    # Wait until every candidate is UP so the click that
                    # armed the recorder (or a lingering Enter) isn't read.
                    while _time.monotonic() < deadline \
                            and gen == getattr(self, "_bind_rec_gen", 0):
                        if not any(u32.GetAsyncKeyState(vk) & 0x8000
                                   for vk in _REC_VKS) \
                                and not (u32.GetAsyncKeyState(0x1B)
                                         & 0x8000):
                            break
                        await asyncio.sleep(0.02)
                    combo = None
                    while _time.monotonic() < deadline \
                            and gen == getattr(self, "_bind_rec_gen", 0):
                        if u32.GetAsyncKeyState(0x1B) & 0x8000:  # Esc
                            combo = ""
                            break
                        hit = next(
                            (nm for vk, nm in _REC_VKS.items()
                             if u32.GetAsyncKeyState(vk) & 0x8000), None)
                        if hit is not None:
                            parts = []
                            if u32.GetAsyncKeyState(0x11) & 0x8000:
                                parts.append("CTRL")
                            if u32.GetAsyncKeyState(0x12) & 0x8000:
                                parts.append("ALT")
                            if u32.GetAsyncKeyState(0x10) & 0x8000:
                                parts.append("SHIFT")
                            parts.append(hit)
                            combo = "+".join(parts)
                            break
                        await asyncio.sleep(0.02)
                    if gen != getattr(self, "_bind_rec_gen", 0):
                        return  # a newer recording superseded this one
                    if combo is None:  # timed out — keep the old bind
                        combo = str(self._ocr_style.get(pref_key, ""))
                    _finish(combo)

                with contextlib.suppress(Exception):
                    self.page.run_task(_poll)

            btn.on_click = _record
            return btn

        hold_bind_btn = _mk_bind_recorder("scan_bind")
        toggle_bind_btn = _mk_bind_recorder("scan_bind_toggle")
        unf_hold_bind_btn = _mk_bind_recorder("unfiltered_bind")
        unf_toggle_bind_btn = _mk_bind_recorder("unfiltered_bind_toggle")

        # Region border visibility (the dashed rectangle on screen).
        _border_on = str(self._ocr_style.get(
            "ocr_region_border", "1")) not in ("0", "False", "false")
        border_icon = ft.Icon(
            ft.Icons.VISIBILITY if _border_on else ft.Icons.VISIBILITY_OFF,
            size=15, color=_TOGGLE_ON if _border_on else _TEXT_FAINT)
        border_btn = ft.Container(
            content=border_icon,
            padding=ft.padding.symmetric(horizontal=6, vertical=3),
            border_radius=6,
            border=ft.border.all(1, "#3a3b3f"),
        )

        def _toggle_border(_ev) -> None:
            cur = str(self._ocr_style.get(
                "ocr_region_border", "1")) not in ("0", "False", "false")
            new = not cur
            self._ocr_style["ocr_region_border"] = "1" if new else "0"
            border_icon.name = (ft.Icons.VISIBILITY if new
                                else ft.Icons.VISIBILITY_OFF)
            border_icon.color = _TOGGLE_ON if new else _TEXT_FAINT
            with contextlib.suppress(Exception):
                border_icon.update()
            if callable(self.on_ocr_style_change):
                _guarded(lambda v: self.on_ocr_style_change(
                    "ocr_region_border", v), 1 if new else 0)

        border_btn.on_click = _toggle_border

        # Live scan status: the overlay writes ocr_state.json on every
        # scan on/off transition (plus a 2s heartbeat) — poll it while
        # the menu is open so the toggle bind visibly works.
        _status_txt = ft.Text("...", size=11, weight=ft.FontWeight.W_600,
                              color=_TEXT_FAINT, no_wrap=True)
        _status_pill = ft.Container(
            content=_status_txt,
            padding=ft.padding.symmetric(horizontal=8, vertical=4),
            border_radius=6, bgcolor="#22252b",
            border=ft.border.all(1, "#3a3b3f"))

        def _read_scan_state():
            try:
                import json as _json
                import os as _os
                import time as _time
                p = _os.path.join(_os.path.expanduser("~"), "AppData",
                                  "Local", "puripuly-heart",
                                  "ocr_state.json")
                with open(p, encoding="utf-8") as fh:
                    st = _json.load(fh)
                if _time.time() - float(st.get("ts", 0)) > 8:
                    return None  # stale — overlay not running
                return st
            except Exception:
                return None

        async def _poll_state() -> None:
            import asyncio
            gen = getattr(self, "_ocr_state_gen", 0) + 1
            self._ocr_state_gen = gen
            while gen == getattr(self, "_ocr_state_gen", 0):
                st = _read_scan_state()
                if st is None:
                    _status_txt.value = t("dashboard.ocr.state.off")
                    _status_txt.color = _TEXT_FAINT
                elif st.get("scan"):
                    _status_txt.value = t("dashboard.ocr.state.on")
                    _status_txt.color = _TOGGLE_ON
                else:
                    _status_txt.value = t("dashboard.ocr.state.idle")
                    _status_txt.color = _TEXT_FAINT
                try:
                    _status_txt.update()
                except Exception:
                    return  # menu closed — control detached
                await asyncio.sleep(0.5)

        with contextlib.suppress(Exception):
            self.page.run_task(_poll_state)

        content = ft.Container(
            content=ft.Column(
                [
                    _row_tt("dashboard.ocr.state",
                                 _status_pill, top=8),
                    _row_tt("dashboard.ocr.menu.window",
                                 _win_btn),
                    _row_tt("dashboard.ocr.menu.foreign_only",
                                 _bool_pill(self._ocr_foreign_only,
                                            _on_foreign)),
                    _row_tt("dashboard.ocr.menu.translate",
                                 _bool_pill(self._ocr_translate,
                                            _on_translate)),
                    _row_tt("dashboard.ocr.menu.xlat_model",
                                 _svc_btn),
                    _row_tt("dashboard.ocr.menu.format", fmt_btn),
                    _row_tt("dashboard.ocr.menu.style", style_btn),
                    _row_tt("dashboard.ocr.scan.hold_bind",
                                 hold_bind_btn),
                    _row_tt("dashboard.ocr.scan.toggle_bind",
                                 toggle_bind_btn),
                    _section_row(t("dashboard.ocr.scan.unfiltered_hold_bind"),
                                 unf_hold_bind_btn,
                                 tooltip=t(
                                     "dashboard.ocr.scan.unfiltered.tooltip")),
                    _section_row(
                        t("dashboard.ocr.scan.unfiltered_toggle_bind"),
                        unf_toggle_bind_btn,
                        tooltip=t("dashboard.ocr.scan.unfiltered.tooltip")),
                    _row_tt("dashboard.ocr.menu.bubbles_only",
                                 _bool_pill(self._ocr_bubbles_only,
                                            _on_bubbles)),
                    _row_tt("dashboard.ocr.menu.ignore_names",
                                 _bool_pill(self._ocr_ignore_names,
                                            _on_names)),
                    _row_tt("dashboard.ocr.menu.ignore_pronouns",
                                 _bool_pill(self._ocr_ignore_pronouns,
                                            _on_pronouns)),
                    _row_tt("dashboard.ocr.menu.ignore_groups",
                                 _mk_style_bool("ignore_groups")),
                    _row_tt("dashboard.ocr.menu.prewarm",
                                 _bool_pill(self._ocr_prewarm, _on_prewarm)),
                    _row_tt("dashboard.ocr.menu.log_chat",
                                 _bool_pill(self.ocr_log_chat, _on_log)),
                    _row_tt("dashboard.ocr.menu.paste_chat",
                                 _bool_pill(self.ocr_paste_chat, _on_paste)),
                    _row_tt("dashboard.ocr.menu.debug_shots",
                                 _mk_style_bool("debug_shots",
                                                default_on=False)),
                    _row_tt(
                        "dashboard.ocr.menu.region_set",
                        ft.Row([set_btn, border_btn, lock_pill], spacing=6,
                               tight=True),
                    ),
                    # Remove the ~340MB OCR module to free disk space; the
                    # download dialog reacquires it on the next OCR use.
                    ft.Container(
                        content=ft.Text(t("dashboard.ocr.menu.remove_module"),
                                        size=11, color="#c76b6b"),
                        padding=ft.padding.symmetric(horizontal=8, vertical=6),
                        border_radius=6,
                        on_click=self._on_ocr_remove_module_click,
                        tooltip=t("dashboard.ocr.menu.remove_module.tooltip"),
                    ),
                    ft.Container(height=6),
                ],
                spacing=0,
                tight=True,
                horizontal_alignment=ft.CrossAxisAlignment.STRETCH,
            ),
        )
        self._ocr_popover_close = self._open_popover_at(
            x, y, content, width=300.0, est_height=760.0)

    def _on_ocr_remove_module_click(self, _e=None) -> None:
        if callable(self._ocr_popover_close):
            with contextlib.suppress(Exception):
                self._ocr_popover_close()
        if callable(self.on_ocr_remove_module):
            self.on_ocr_remove_module()

    def _set_ocr_region(self) -> None:
        if not self._ocr_on:
            self._on_ocr_btn_click(None)
        if callable(self.on_ocr_region_set):
            self.on_ocr_region_set()

    def _toggle_ocr_foreign_only(self) -> None:
        self._ocr_foreign_only = not self._ocr_foreign_only
        if callable(self.on_ocr_foreign_change):
            self.on_ocr_foreign_change(self._ocr_foreign_only)

    def _toggle_ocr_ignore_names(self) -> None:
        self._ocr_ignore_names = not self._ocr_ignore_names
        if callable(self.on_ocr_ignore_names_change):
            self.on_ocr_ignore_names_change(self._ocr_ignore_names)

    def _toggle_ocr_ignore_pronouns(self) -> None:
        self._ocr_ignore_pronouns = not self._ocr_ignore_pronouns
        if callable(self.on_ocr_ignore_pronouns_change):
            self.on_ocr_ignore_pronouns_change(self._ocr_ignore_pronouns)

    def _toggle_ocr_translate(self) -> None:
        self._ocr_translate = not self._ocr_translate
        if callable(self.on_ocr_translate_change):
            self.on_ocr_translate_change(self._ocr_translate)

    def _toggle_ocr_log_chat(self) -> None:
        self.ocr_log_chat = not self.ocr_log_chat
        self._save_ocr_pref("log_chat", self.ocr_log_chat)

    @staticmethod
    def _save_ocr_pref(key: str, value) -> None:
        with contextlib.suppress(Exception):
            from puripuly_heart.ocr.manager import save_ocr_pref

            save_ocr_pref(key, value)

    def _toggle_ocr_vrchat_only(self) -> None:
        self._ocr_vrchat_only = not self._ocr_vrchat_only
        self._save_ocr_pref("vrchat_only", self._ocr_vrchat_only)
        if callable(self.on_ocr_scope_change):
            self.on_ocr_scope_change(self._ocr_vrchat_only)

    def _toggle_ocr_bubbles(self) -> None:
        self._ocr_bubbles_only = not self._ocr_bubbles_only
        if callable(self.on_ocr_bubbles_change):
            self.on_ocr_bubbles_change(self._ocr_bubbles_only)

    def _toggle_ocr_prewarm(self) -> None:
        self._ocr_prewarm = not self._ocr_prewarm
        if callable(self.on_ocr_prewarm_change):
            self.on_ocr_prewarm_change(self._ocr_prewarm)

    def _toggle_ocr_region(self) -> None:
        # Selecting a region needs the overlay running — flip the pill on
        # first so its visual state matches reality.
        if not self._ocr_on:
            self._on_ocr_btn_click(None)
        if callable(self.on_ocr_region_toggle):
            self.on_ocr_region_toggle()

    def _toggle_peer_translation(self) -> None:
        self._peer_showing_error = False
        enabled = True
        if self._overlay_peer_contract is not None:
            enabled = not self._overlay_peer_contract.peer.intent_enabled
        if self.on_toggle_peer_translation:
            self.on_toggle_peer_translation(enabled)

    # ── State sync ───────────────────────────────────────────────────────────

    def _sync_stt_button_state(self) -> None:
        self._row_stt.set_state(self.is_stt_on, warning=self._stt_showing_warning, error=self._stt_showing_error)
        if hasattr(self, "_mini_stt_btn"):
            self._mini_stt_btn.set_state(self.is_stt_on, warning=self._stt_showing_warning, error=self._stt_showing_error)
        if hasattr(self, "_vrc_mute_sync_btn"):
            self._refresh_vrc_mute_sync_btn()
        # Mic state gates the model-loading banner (hidden while all channels
        # are off), so re-evaluate the notice like the peer path does.
        with contextlib.suppress(Exception):
            self._sync_notice()

    def _on_auto_detect_badge_click(self, _e=None) -> None:
        val = not bool(self._auto_detect_voice)
        self._auto_detect_voice = val
        self._sync_auto_detect_badge()
        self._refresh_language_rows()
        self._rebuild_extra_peer_src_rows()
        if callable(self.on_auto_detect_voice_change):
            self.on_auto_detect_voice_change(val)

    def _sync_auto_detect_badge(self) -> None:
        for icon in getattr(self, "_auto_detect_badge_icons", []):
            icon.color = _TOGGLE_ON if self._auto_detect_voice else _TEXT_FAINT
            try:
                icon.update()
            except Exception:
                pass

    def _sync_translation_button_state(self) -> None:
        self._row_trans.set_state(self.is_translation_on, warning=self._translation_showing_warning)
        if hasattr(self, "_mini_trans_btn"):
            self._mini_trans_btn.set_state(self.is_translation_on, warning=self._translation_showing_warning)
        # Mute the language panel while TRANS is off: the pickers still label
        # incoming voice, but full brightness read as "translation is active"
        # (a zh user tried zh->zh because the card looked live with TRANS off).
        for attr in ("_lang_panel", "_peer_panel"):
            panel = getattr(self, attr, None)
            if panel is None:
                continue
            panel.opacity = 1.0 if self.is_translation_on else 0.45
            panel.tooltip = (
                None if self.is_translation_on
                else t("dashboard.tooltip.lang_panel_trans_off")
            )
            try:
                panel.update()
            except Exception:
                pass

    def _sync_overlay_peer_buttons(self) -> None:
        contract = self._overlay_peer_contract
        if contract is None:
            self._row_peer.set_state(False)
            self._row_overlay.set_state(False)
            self._sync_overlay_header_btn(active=False)
            self._sync_notice()
            return
        peer_on = contract.peer.state == "on"
        peer_warn = contract.peer.state == "warning"
        self._row_peer.set_state(peer_on, warning=peer_warn, error=self._peer_showing_error)
        if hasattr(self, "_mini_peer_btn"):
            self._mini_peer_btn.set_state(peer_on, warning=peer_warn, error=self._peer_showing_error)
        overlay_on = contract.overlay.state == "on"
        overlay_warn = contract.overlay.state == "warning"
        self._row_overlay.set_state(overlay_on, warning=overlay_warn)
        self._sync_overlay_header_btn(active=overlay_on, warning=overlay_warn)
        self._sync_notice()

    def _sync_overlay_header_btn(self, *, active: bool, warning: bool = False) -> None:
        btn = self._overlay_header_btn
        if btn is None:
            return
        if warning:
            color = "#e0a030"
            bg = "#332800"
            border = ft.border.all(1, "#e0a030")
        elif active:
            color = _TOGGLE_ON
            bg = "#1a2e2a"
            border = ft.border.all(1, _TOGGLE_ON)
        else:
            color = _TEXT_FAINT
            bg = ft.Colors.TRANSPARENT
            border = ft.border.all(1, "#3a3b3f")
        btn.bgcolor = bg
        btn.border = border
        self._overlay_header_text.color = color
        # The VR/PC chip and lock state only make sense while the overlay is on.
        self._overlay_active = bool(active)
        self._refresh_overlay_mode_chip()
        self._refresh_overlay_lock_icon()
        try:
            btn.update()
        except Exception:
            pass

    # Compatibility aliases used by controller
    @property
    def stt_button(self): return self._row_stt
    @property
    def peer_button(self): return self._row_peer
    @property
    def trans_button(self): return self._row_trans
    @property
    def overlay_button(self): return self._row_overlay

    @property
    def single_turn_mode(self) -> bool:
        return self._single_turn_mode_backing

    @single_turn_mode.setter
    def single_turn_mode(self, value: bool) -> None:
        self._single_turn_mode_backing = bool(value)
        # Keep the right-click menu button in sync so the button always reflects
        # the persisted setting, not just the hardcoded __init__ default.
        if hasattr(self, "_overlay_single_turn"):
            self._overlay_single_turn = bool(value)

    # ── STT toggle ───────────────────────────────────────────────────────────

    def _toggle_stt(self):
        self._stt_showing_error = False
        if self.is_stt_on:
            self.is_stt_on = False
            self._stt_showing_warning = False
        elif self._stt_showing_warning:
            self._stt_showing_warning = False
        elif self.stt_needs_key:
            self._stt_showing_warning = True
            self.set_display_text(t("dashboard.warn_stt_key"))
        else:
            self.is_stt_on = True
            self._stt_showing_warning = False
        self._sync_stt_button_state()
        if self.on_toggle_stt:
            self.on_toggle_stt(self.is_stt_on)

    # ── Translation toggle ───────────────────────────────────────────────────

    def _toggle_translation(self):
        if self.is_translation_on:
            self.is_translation_on = False
            self._translation_showing_warning = False
        elif self._translation_showing_warning:
            self._translation_showing_warning = False
        elif self.translation_needs_key:
            self._translation_showing_warning = True
            self.set_display_text(t("dashboard.warn_llm_key"))
        else:
            self.is_translation_on = True
            self._translation_showing_warning = False
        self._sync_translation_button_state()
        self.is_power_on = self.is_translation_on
        if self.on_toggle_translation:
            self.on_toggle_translation(self.is_translation_on)

    # ── Chat ─────────────────────────────────────────────────────────────────

    def _on_overlay_lock_click(self, e) -> None:
        new_locked = not self._overlay_locked
        self.set_overlay_locked(new_locked)
        if callable(self.on_overlay_lock_change):
            self.on_overlay_lock_change(new_locked)

    def set_overlay_locked(self, locked: bool) -> None:
        self._overlay_locked = locked
        self._refresh_overlay_lock_icon()

    def _refresh_overlay_lock_icon(self) -> None:
        icon = getattr(self, "_overlay_lock_icon", None)
        side = getattr(self, "_overlay_lock_side", None)
        if icon is None:
            return
        locked = self._overlay_locked
        icon.name = ft.Icons.LOCK if locked else ft.Icons.LOCK_OPEN
        # Only light the lock teal while the overlay is actually on; when it's off the
        # whole button is dim, so a glowing lock looks out of place.
        if locked and self._overlay_active:
            icon.color = _TOGGLE_ON
        else:
            icon.color = _TEXT_FAINT
        if side is not None:
            side.tooltip = (
                t("dashboard.overlay.lock.locked") if locked else t("dashboard.overlay.lock.unlocked")
            )
        try:
            icon.update()
        except Exception:
            pass

    def set_overlay_mode(self, target: str | None) -> None:
        """Record which overlay target is resolved (steamvr/desktop) and refresh chip."""
        self._overlay_mode_value = (target or "").strip().lower() or None
        self._refresh_overlay_mode_chip()

    def _refresh_overlay_mode_chip(self) -> None:
        """Show the VR/PC chip only while the overlay is on."""
        chip = getattr(self, "_overlay_mode_chip", None)
        label = getattr(self, "_overlay_mode_text", None)
        if chip is None or label is None:
            return
        normalized = self._overlay_mode_value if self._overlay_active else None
        if normalized == "steamvr":
            label.value = t("dashboard.overlay.mode.vr_short")
            label.color = "#7fd4c4"
            chip.bgcolor = "#1f3a35"
            chip.tooltip = t("dashboard.overlay.mode.vr_tooltip")
            chip.visible = True
        elif normalized == "desktop":
            label.value = t("dashboard.overlay.mode.desktop_short")
            label.color = "#a8b0bd"
            chip.bgcolor = "#33343a"
            chip.tooltip = t("dashboard.overlay.mode.desktop_tooltip")
            chip.visible = True
        else:
            chip.visible = False
        try:
            chip.update()
        except Exception:
            pass

    def _on_overlay_right_click(self, e) -> None:
        # ── helpers ──────────────────────────────────────────────────────────
        def _pill(label: str, active: bool, on_click, expand: bool = False) -> ft.Container:
            return ft.Container(
                content=ft.Text(
                    label, size=11,
                    color=_TOGGLE_ON if active else _TEXT_MUTED,
                    weight=ft.FontWeight.W_600,
                    text_align=ft.TextAlign.CENTER,
                    no_wrap=True,
                ),
                on_click=on_click,
                padding=ft.padding.symmetric(horizontal=8, vertical=4),
                border_radius=6,
                expand=expand,
                bgcolor="#1a2e2a" if active else ft.Colors.TRANSPARENT,
                border=ft.border.all(1, _TOGGLE_ON if active else "#3a3b3f"),
            )

        def _section_row(label: str, control: Any, top: int = 4,
                         tooltip: str | None = None) -> ft.Container:
            _row: list[Any] = [ft.Text(label, size=11, color=_TEXT_MUTED)]
            if tooltip:
                _row.append(ft.Container(
                    content=ft.Icon(ft.Icons.INFO_OUTLINE, size=11, color=_TEXT_FAINT),
                    tooltip=tooltip,
                    padding=ft.padding.only(left=3),
                ))
            _row.append(ft.Container(expand=True))
            _row.append(control)
            return ft.Container(
                content=ft.Row(
                    _row, spacing=0,
                    vertical_alignment=ft.CrossAxisAlignment.CENTER,
                ),
                padding=ft.padding.only(left=10, right=10, top=top, bottom=2),
            )


        def _row_tt(key: str, control, top: int = 4) -> ft.Container:
            # Labeled row with an auto info tooltip from '<key>.tooltip'.
            return _section_row(t(key), control, top=top,
                                tooltip=t(key + ".tooltip"))

        def _bool_pill(state_ref: list[bool], on_change) -> ft.Container:
            lbl = ft.Text(
                t("settings.option.on") if state_ref[0] else t("settings.option.off"),
                size=11,
                color=_TOGGLE_ON if state_ref[0] else _TEXT_FAINT,
                weight=ft.FontWeight.W_600,
            )
            box = ft.Container(
                content=lbl,
                padding=ft.padding.symmetric(horizontal=8, vertical=4),
                border_radius=6,
                border=ft.border.all(1, _TOGGLE_ON if state_ref[0] else "#3a3b3f"),
            )
            def _click(_ev, _r=state_ref, _l=lbl, _b=box):
                _r[0] = not _r[0]
                _l.value = t("settings.option.on") if _r[0] else t("settings.option.off")
                _l.color = _TOGGLE_ON if _r[0] else _TEXT_FAINT
                _b.border = ft.border.all(1, _TOGGLE_ON if _r[0] else "#3a3b3f")
                try: _l.update(); _b.update()
                except Exception: pass
                on_change(_r[0])
            box.on_click = _click
            return box

        # ── opacity slider ────────────────────────────────────────────────────
        alpha_pct = ft.Text(
            f"{int(round(self._overlay_background_alpha * 100))}%",
            size=11, color=_TEXT_MUTED, width=32, text_align=ft.TextAlign.RIGHT,
        )
        slider = ft.Slider(
            value=self._overlay_background_alpha, min=0.0, max=1.0, divisions=100,
            active_color=_TOGGLE_ON, inactive_color=_TOGGLE_OFF, thumb_color=_TOGGLE_ON,
            expand=True,
        )
        def _on_slider(ev):
            alpha = round(float(ev.control.value), 2)
            self._overlay_background_alpha = alpha
            alpha_pct.value = f"{int(round(alpha * 100))}%"
            try: alpha_pct.update()
            except Exception: pass
            if callable(self.on_overlay_transparency_change):
                self.on_overlay_transparency_change(alpha)
        slider.on_change = _on_slider

        # ── mode pills (Auto / VR / Desktop) ─────────────────────────────────
        def _current_mode() -> str:
            return "auto" if self._overlay_auto_switch else self._overlay_target_pref

        mode_pills: list[Any] = []

        def _make_mode_pill(mode: str, label: str):
            pill_ref: list[Any] = [None]

            def _click(_ev, _m=mode):
                if _current_mode() == _m:
                    return
                if _m == "auto":
                    self._overlay_auto_switch = True
                else:
                    self._overlay_auto_switch = False
                    self._overlay_target_pref = _m
                if callable(self.on_overlay_mode_select):
                    self.on_overlay_mode_select(_m)
                _close = getattr(self, "_overlay_popover_close", None)
                if callable(_close):
                    _close()

            pil = _pill(label, _current_mode() == mode, _click, expand=True)
            pill_ref[0] = pil
            return pil

        _mode_row = ft.Container(
            content=ft.Column([
                ft.Row([
                    ft.Text(t("dashboard.overlay.mode.label"), size=10, color=_TEXT_FAINT),
                    ft.Container(
                        content=ft.Icon(ft.Icons.INFO_OUTLINE, size=11,
                                        color=_TEXT_FAINT),
                        tooltip=t("dashboard.overlay.mode.label.tooltip"),
                        padding=ft.padding.only(left=3),
                    ),
                ], spacing=0, tight=True,
                   vertical_alignment=ft.CrossAxisAlignment.CENTER),
                ft.Row([
                    _make_mode_pill("auto",    t("dashboard.overlay.mode.auto_option")),
                    _make_mode_pill("steamvr", t("dashboard.overlay.mode.vr_option")),
                    _make_mode_pill("desktop", t("dashboard.overlay.mode.desktop_option")),
                ], spacing=4),
            ], spacing=4, tight=True),
            padding=ft.padding.only(left=10, right=10, top=8, bottom=4),
        )

        # ── single-turn ───────────────────────────────────────────────────────
        _st_ref = [self._overlay_single_turn]
        def _on_single(val: bool):
            self._overlay_single_turn = val
            if callable(self.on_overlay_single_turn_change):
                self.on_overlay_single_turn_change(val)
        _single_row = _row_tt(
            "dashboard.overlay.single_turn.label",
            _bool_pill(_st_ref, _on_single),
        )

        # ── display: button showing summary + inline checkbox expansion ─────────
        _disp_spec = [
            ("dashboard.overlay.show_original",     "_overlay_show_original",     "show_peer_original",  "orig"),
            ("dashboard.overlay.show_translation",  "_overlay_show_translation",  "show_translation",    "trans"),
            ("dashboard.overlay.show_romanization", "_overlay_show_romanization", "show_romanization",   "latin"),
        ]

        def _disp_summary() -> str:
            parts = [short for _, attr, _, short in _disp_spec if getattr(self, attr)]
            return " + ".join(parts) if parts else t("settings.option.off")

        _disp_btn_text = ft.Text(
            _disp_summary(), size=11, color=_TOGGLE_ON,
            weight=ft.FontWeight.W_600, no_wrap=True, overflow=ft.TextOverflow.ELLIPSIS,
        )
        _disp_btn = ft.Container(
            content=_disp_btn_text,
            padding=ft.padding.symmetric(horizontal=8, vertical=4),
            border_radius=6,
            bgcolor="#1a2e2a",
            border=ft.border.all(1, _TOGGLE_ON),
        )

        # Build inline checkbox rows (hidden until button clicked)
        _chk_rows: list[Any] = []
        for key, attr, field_name, _short in _disp_spec:
            state = [getattr(self, attr)]
            _lbl = ft.Text(t(key), size=12, color=_TEXT_PRIMARY, expand=True)
            _chk_icon = ft.Icon(
                ft.Icons.CHECK_BOX if state[0] else ft.Icons.CHECK_BOX_OUTLINE_BLANK,
                size=15, color=_TOGGLE_ON if state[0] else _TEXT_FAINT,
            )
            def _on_row(_ev, _attr=attr, _fn=field_name, _s=state, _ic=_chk_icon):
                _s[0] = not _s[0]
                setattr(self, _attr, _s[0])
                _ic.name = ft.Icons.CHECK_BOX if _s[0] else ft.Icons.CHECK_BOX_OUTLINE_BLANK
                _ic.color = _TOGGLE_ON if _s[0] else _TEXT_FAINT
                _disp_btn_text.value = _disp_summary()
                _disp_btn.bgcolor = "#1a2e2a" if any(
                    getattr(self, a) for _, a, _, _sh in _disp_spec
                ) else ft.Colors.TRANSPARENT
                try:
                    _ic.update(); _disp_btn_text.update(); _disp_btn.update()
                except Exception: pass
                if callable(self.on_overlay_display_toggle):
                    self.on_overlay_display_toggle(_fn, _s[0])
            _chk_rows.append(ft.Container(
                content=ft.Row([_chk_icon, _lbl], spacing=8,
                               vertical_alignment=ft.CrossAxisAlignment.CENTER),
                padding=ft.padding.only(left=18, right=10, top=6, bottom=6),
                border_radius=5,
                on_click=_on_row,
                on_hover=lambda e: (
                    setattr(e.control, "bgcolor", "#2a3040" if e.data == "true" else ft.Colors.TRANSPARENT)
                    or (e.control.update() if e.control.page else None)
                ),
            ))

        # ── per-language reading rows (indented under "Show pinyin/latin") ──────
        # A native reader can hide the reading for their own language while keeping
        # the others (zh user: no pinyin, still sees Korean romaja). These do not
        # feed the summary pill — the master row above represents them.
        _reading_spec = [
            ("dashboard.overlay.reading.pinyin", "_overlay_show_pinyin", "show_pinyin"),
            ("dashboard.overlay.reading.romaji", "_overlay_show_romaji", "show_romaji"),
            ("dashboard.overlay.reading.romaja", "_overlay_show_romaja", "show_romaja"),
            ("dashboard.overlay.reading.latin",  "_overlay_show_latin",  "show_latin"),
        ]
        for key, attr, field_name in _reading_spec:
            state = [getattr(self, attr)]
            _lbl = ft.Text(t(key), size=11, color=_TEXT_PRIMARY, expand=True)
            _chk_icon = ft.Icon(
                ft.Icons.CHECK_BOX if state[0] else ft.Icons.CHECK_BOX_OUTLINE_BLANK,
                size=14, color=_TOGGLE_ON if state[0] else _TEXT_FAINT,
            )
            def _on_reading_row(_ev, _attr=attr, _fn=field_name, _s=state, _ic=_chk_icon):
                _s[0] = not _s[0]
                setattr(self, _attr, _s[0])
                _ic.name = ft.Icons.CHECK_BOX if _s[0] else ft.Icons.CHECK_BOX_OUTLINE_BLANK
                _ic.color = _TOGGLE_ON if _s[0] else _TEXT_FAINT
                try:
                    _ic.update()
                except Exception: pass
                if callable(self.on_overlay_display_toggle):
                    self.on_overlay_display_toggle(_fn, _s[0])
            _chk_rows.append(ft.Container(
                content=ft.Row([_chk_icon, _lbl], spacing=8,
                               vertical_alignment=ft.CrossAxisAlignment.CENTER),
                padding=ft.padding.only(left=34, right=10, top=4, bottom=4),
                border_radius=5,
                on_click=_on_reading_row,
                on_hover=lambda e: (
                    setattr(e.control, "bgcolor", "#2a3040" if e.data == "true" else ft.Colors.TRANSPARENT)
                    or (e.control.update() if e.control.page else None)
                ),
            ))

        _disp_rows_col = ft.Column(_chk_rows, spacing=0, tight=True, visible=False)

        _disp_expanded = [False]
        def _toggle_disp(_ev):
            _disp_expanded[0] = not _disp_expanded[0]
            _disp_rows_col.visible = _disp_expanded[0]
            try: _disp_rows_col.update()
            except Exception: pass

        _disp_btn.on_click = _toggle_disp
        _disp_pill_row = ft.Column([
            _row_tt("dashboard.overlay.options.display", _disp_btn),
            _disp_rows_col,
        ], spacing=0, tight=True)

        # ── size: button showing current preset + inline radio expansion ────────
        from puripuly_heart.config.settings import DESKTOP_FLET_SIZE_PRESET_DISPLAY_ORDER

        def _size_label(preset: str) -> str:
            return t(f"settings.overlay.desktop.size.option.{preset}", default=preset)

        _size_btn_text = ft.Text(
            _size_label(self._overlay_size_preset), size=11, color=_TOGGLE_ON,
            weight=ft.FontWeight.W_600, no_wrap=True, overflow=ft.TextOverflow.ELLIPSIS,
        )
        _size_btn = ft.Container(
            content=_size_btn_text,
            padding=ft.padding.symmetric(horizontal=8, vertical=4),
            border_radius=6,
            bgcolor="#1a2e2a",
            border=ft.border.all(1, _TOGGLE_ON),
        )

        _size_state = [self._overlay_size_preset]
        _size_icons: dict[str, Any] = {}
        _size_rows: list[Any] = []
        for _preset in DESKTOP_FLET_SIZE_PRESET_DISPLAY_ORDER:
            _active = _preset == _size_state[0]
            _radio_icon = ft.Icon(
                ft.Icons.RADIO_BUTTON_CHECKED if _active else ft.Icons.RADIO_BUTTON_UNCHECKED,
                size=15, color=_TOGGLE_ON if _active else _TEXT_FAINT,
            )
            _size_icons[_preset] = _radio_icon
            _row_lbl = ft.Text(_size_label(_preset), size=12, color=_TEXT_PRIMARY, expand=True)

            def _on_size_row(_ev, _p=_preset):
                if _size_state[0] == _p:
                    return
                _size_state[0] = _p
                self._overlay_size_preset = _p
                for _k, _ic in _size_icons.items():
                    _sel = _k == _p
                    _ic.name = (
                        ft.Icons.RADIO_BUTTON_CHECKED if _sel
                        else ft.Icons.RADIO_BUTTON_UNCHECKED
                    )
                    _ic.color = _TOGGLE_ON if _sel else _TEXT_FAINT
                _size_btn_text.value = _size_label(_p)
                try:
                    _size_btn_text.update()
                    for _ic in _size_icons.values():
                        _ic.update()
                except Exception:
                    pass
                if callable(self.on_overlay_size_select):
                    self.on_overlay_size_select(_p)

            _size_rows.append(ft.Container(
                content=ft.Row([_radio_icon, _row_lbl], spacing=8,
                               vertical_alignment=ft.CrossAxisAlignment.CENTER),
                padding=ft.padding.only(left=18, right=10, top=6, bottom=6),
                border_radius=5,
                on_click=_on_size_row,
                on_hover=lambda e: (
                    setattr(e.control, "bgcolor", "#2a3040" if e.data == "true" else ft.Colors.TRANSPARENT)
                    or (e.control.update() if e.control.page else None)
                ),
            ))

        _size_rows_col = ft.Column(_size_rows, spacing=0, tight=True, visible=False)
        _size_expanded = [False]

        def _toggle_size(_ev):
            _size_expanded[0] = not _size_expanded[0]
            _size_rows_col.visible = _size_expanded[0]
            try: _size_rows_col.update()
            except Exception: pass

        _size_btn.on_click = _toggle_size
        _size_pill_row = ft.Column([
            _row_tt("dashboard.overlay.options.size", _size_btn),
            _size_rows_col,
        ], spacing=0, tight=True)

        # ── show voice / show text ────────────────────────────────────────────
        _v_ref = [self._self_in_overlay]
        def _on_voice(val: bool):
            self._self_in_overlay = val
            if callable(self.on_self_in_overlay_toggle):
                self.on_self_in_overlay_toggle(val)
        _voice_row = _row_tt("dashboard.overlay.show_voice", _bool_pill(_v_ref, _on_voice))

        _tx_ref = [self._typed_in_overlay]
        def _on_typed(val: bool):
            self._typed_in_overlay = val
            if callable(self.on_typed_in_overlay_toggle):
                self.on_typed_in_overlay_toggle(val)
        _text_row = _row_tt("dashboard.overlay.show_text", _bool_pill(_tx_ref, _on_typed))

        _pp_ref = [self._overlay_peer_live_preview]
        def _on_peer_preview(val: bool):
            self._overlay_peer_live_preview = val
            if callable(self.on_overlay_peer_preview_toggle):
                self.on_overlay_peer_preview_toggle(val)
        _pp_provider = str(getattr(self, "_current_peer_stt_provider_value", "") or "")
        from puripuly_heart.config.settings import peer_live_preview_supported
        from puripuly_heart.ui.i18n import provider_label
        if _pp_provider and not peer_live_preview_supported(_pp_provider):
            # this LISTEN model only reports finished lines: a greyed, inert
            # Off pill; the (i) says why
            _peer_preview_row = _section_row(
                t("dashboard.overlay.peer_preview"),
                ft.Container(
                    content=ft.Text(
                        t("settings.option.off"), size=11,
                        color=_TEXT_FAINT, weight=ft.FontWeight.W_600,
                    ),
                    padding=ft.padding.symmetric(horizontal=8, vertical=4),
                    border_radius=6,
                    border=ft.border.all(1, "#3a3b3f"),
                    opacity=0.45,
                ),
                tooltip=t(
                    "settings.overlay.peer_live_preview.unavailable_tip",
                    model=provider_label(_pp_provider),
                ),
            )
        else:
            _peer_preview_row = _row_tt(
                "dashboard.overlay.peer_preview", _bool_pill(_pp_ref, _on_peer_preview))

        # ── character edge style (r362) ───────────────────────────────────────
        # Same expanding picker as Size: a 248px popover cannot hold five style
        # names side by side, and translations only make them longer.
        _EDGE_STYLES = ("none", "shadow", "raised", "depressed", "outline")

        def _edge_label(style: str) -> str:
            return t(f"settings.overlay.edge_style.{style}", default=style)

        _edge_btn_text = ft.Text(
            _edge_label(self._overlay_edge_style), size=11, color=_TOGGLE_ON,
            weight=ft.FontWeight.W_600, no_wrap=True, overflow=ft.TextOverflow.ELLIPSIS,
        )
        _edge_btn = ft.Container(
            content=_edge_btn_text,
            padding=ft.padding.symmetric(horizontal=8, vertical=4),
            border_radius=6,
            bgcolor="#1a2e2a",
            border=ft.border.all(1, _TOGGLE_ON),
        )

        _edge_state = [self._overlay_edge_style]
        _edge_icons: dict[str, Any] = {}
        _edge_rows: list[Any] = []
        for _style in _EDGE_STYLES:
            _active = _style == _edge_state[0]
            _edge_icon = ft.Icon(
                ft.Icons.RADIO_BUTTON_CHECKED if _active else ft.Icons.RADIO_BUTTON_UNCHECKED,
                size=15, color=_TOGGLE_ON if _active else _TEXT_FAINT,
            )
            _edge_icons[_style] = _edge_icon
            _edge_lbl = ft.Text(_edge_label(_style), size=12, color=_TEXT_PRIMARY, expand=True)

            def _on_edge_row(_ev, _s=_style):
                if _edge_state[0] == _s:
                    return
                _edge_state[0] = _s
                self._overlay_edge_style = _s
                for _k, _ic in _edge_icons.items():
                    _sel = _k == _s
                    _ic.name = (
                        ft.Icons.RADIO_BUTTON_CHECKED if _sel
                        else ft.Icons.RADIO_BUTTON_UNCHECKED
                    )
                    _ic.color = _TOGGLE_ON if _sel else _TEXT_FAINT
                _edge_btn_text.value = _edge_label(_s)
                try:
                    _edge_btn_text.update()
                    for _ic in _edge_icons.values():
                        _ic.update()
                except Exception:
                    pass
                if callable(self.on_overlay_edge_style_change):
                    self.on_overlay_edge_style_change(_s)

            _edge_rows.append(ft.Container(
                content=ft.Row([_edge_icon, _edge_lbl], spacing=8,
                               vertical_alignment=ft.CrossAxisAlignment.CENTER),
                padding=ft.padding.only(left=18, right=10, top=6, bottom=6),
                border_radius=5,
                on_click=_on_edge_row,
                on_hover=lambda e: (
                    setattr(e.control, "bgcolor", "#2a3040" if e.data == "true" else ft.Colors.TRANSPARENT)
                    or (e.control.update() if e.control.page else None)
                ),
            ))

        _edge_rows_col = ft.Column(_edge_rows, spacing=0, tight=True, visible=False)
        _edge_expanded = [False]

        def _toggle_edge(_ev):
            _edge_expanded[0] = not _edge_expanded[0]
            _edge_rows_col.visible = _edge_expanded[0]
            try:
                _edge_rows_col.update()
            except Exception:
                pass

        _edge_btn.on_click = _toggle_edge
        _edge_row = ft.Column([
            _row_tt("settings.overlay.edge_style", _edge_btn),
            _edge_rows_col,
        ], spacing=0, tight=True)

        # ── text background (r363) ────────────────────────────────────────────
        # Full width, like the opacity slider above it — a slider sharing a row
        # with its label has nowhere to go in a narrow popover.
        text_bg_pct = ft.Text(
            f"{int(round(self._overlay_text_background_alpha * 100))}%",
            size=11, color=_TEXT_MUTED, width=32, text_align=ft.TextAlign.RIGHT,
        )
        text_bg_slider = ft.Slider(
            value=self._overlay_text_background_alpha, min=0.0, max=1.0, divisions=100,
            active_color=_TOGGLE_ON, inactive_color=_TOGGLE_OFF, thumb_color=_TOGGLE_ON,
            expand=True,
        )

        def _on_text_bg(ev):
            alpha = round(float(ev.control.value), 2)
            self._overlay_text_background_alpha = alpha
            text_bg_pct.value = f"{int(round(alpha * 100))}%"
            try:
                text_bg_pct.update()
            except Exception:
                pass
            if callable(self.on_overlay_text_background_change):
                self.on_overlay_text_background_change(alpha)

        text_bg_slider.on_change = _on_text_bg
        _text_bg_row = ft.Column([
            ft.Container(
                content=ft.Row([
                    ft.Text(t("settings.overlay.text_background.title"),
                            size=11, color=_TEXT_MUTED),
                    ft.Container(
                        content=ft.Icon(ft.Icons.INFO_OUTLINE, size=11, color=_TEXT_FAINT),
                        tooltip=t("settings.overlay.text_background.tooltip"),
                        padding=ft.padding.only(left=3),
                    ),
                ], spacing=0, tight=True),
                padding=ft.padding.only(left=10, right=10, top=4, bottom=0),
            ),
            ft.Container(
                content=ft.Row([text_bg_slider, text_bg_pct], spacing=6,
                               vertical_alignment=ft.CrossAxisAlignment.CENTER),
                padding=ft.padding.only(left=10, right=10, top=0, bottom=2),
            ),
        ], spacing=0, tight=True)

        # ── divider helper ────────────────────────────────────────────────────
        def _div() -> ft.Container:
            return ft.Container(height=1, bgcolor="#3a3b3f",
                                margin=ft.margin.symmetric(vertical=3, horizontal=6))

        _, y = self._tap_xy(e)
        content = ft.Container(
            content=ft.Column(
                [
                    ft.Container(
                        content=ft.Row([
                            ft.Icon(ft.Icons.TUNE, size=13, color=_TEXT_MUTED),
                            ft.Text(t("dashboard.overlay.options.title"), size=12,
                                    color=_TEXT_MUTED, weight=ft.FontWeight.W_600),
                        ], spacing=6, tight=True),
                        padding=ft.padding.only(left=10, right=10, top=8, bottom=0),
                    ),
                    _mode_row,
                    _div(),
                    ft.Container(
                        content=ft.Row([slider, alpha_pct], spacing=6,
                                       vertical_alignment=ft.CrossAxisAlignment.CENTER),
                        padding=ft.padding.only(left=10, right=10, top=2, bottom=2),
                    ),
                    # Two-turn mode disabled — the single/two-turn toggle is hidden.
                    # _div(),
                    # _single_row,
                    _div(),
                    _disp_pill_row,
                    _div(),
                    _size_pill_row,
                    _div(),
                    _edge_row,
                    _text_bg_row,
                    _div(),
                    _voice_row,
                    _text_row,
                    _peer_preview_row,
                    ft.Container(height=4),
                ],
                spacing=0,
                tight=True,
                horizontal_alignment=ft.CrossAxisAlignment.STRETCH,
            ),
        )
        self._overlay_popover_close = self._open_popover_at(
            0.0, y, content, width=248.0, right_side=True,
            est_height=500.0,
        )

    def set_overlay_edge_style(self, style: str) -> None:
        """r362: reflect the saved caption edge style in the menu."""
        text = str(style or "").strip().lower()
        if text in ("none", "shadow", "raised", "depressed", "outline"):
            self._overlay_edge_style = text

    def set_overlay_text_background_alpha(self, alpha: float) -> None:
        """r363: reflect the saved text-background opacity in the menu."""
        self._overlay_text_background_alpha = max(0.0, min(1.0, float(alpha)))

    def set_overlay_background_alpha(self, alpha: float) -> None:
        self._overlay_background_alpha = max(0.0, min(1.0, float(alpha)))

    def set_overlay_size_preset(self, size_preset: str) -> None:
        """Keep the dashboard's Size submenu in sync with the active preset.

        Called when the size changes from Settings (or anywhere else) so the
        right-click menu always opens showing the real current size.
        """
        if isinstance(size_preset, str) and size_preset:
            self._overlay_size_preset = size_preset

    def _open_popover_at(self, x: float, y: float, content: ft.Control,
                         width: float | None = None, clamp_width: float | None = None,
                         right_side: bool = False,
                         est_height: float | None = None):
        """Show an arbitrary popover panel anchored near page coordinates (x, y).

        width=None lets the panel size tightly to its content (menus). The panel is
        clamped to the window so it never gets clipped at an edge. Returns close().
        right_side=True anchors to the right edge of the page (ignores x), so the
        popup never overflows when the window is narrow.
        est_height: approximate content height — tall menus anchor upward to fit,
        and when the WINDOW is shorter than the menu the panel is capped to the
        window height and scrolls instead of getting cut off at the bottom.
        """
        if not self.page:
            return lambda: None
        holder: dict = {}

        def _close() -> None:
            try:
                # give back the resize hook we hijacked — leaving ours
                # installed permanently unhooks the steam tab-strip re-fit
                if getattr(self.page, "on_resized", None) is holder.get("hook"):
                    self.page.on_resized = holder.get("prev_resize")
            except Exception:
                pass
            try:
                self.page.overlay.remove(holder["root"])
                self.page.update()
            except Exception:
                pass

        margin = 8.0
        page_h = float(getattr(self.page, "height", 0) or 0)
        top = y
        if page_h:
            top = min(top, max(margin, page_h - margin - 56.0))
        top = max(margin, top)
        panel_height: float | None = None
        if est_height and page_h:
            avail = page_h - 2 * margin
            if est_height >= avail:
                # Window shorter than the menu: pin to the top, cap the
                # panel to the window and let the content scroll.
                top = margin
                panel_height = avail
                content = ft.Column([content], scroll=ft.ScrollMode.AUTO,
                                    tight=True)
            else:
                # Fits — but anchor upward so the bottom never clips.
                top = max(margin, min(top, page_h - margin - est_height))

        if right_side:
            panel = ft.Container(
                content=content,
                width=width,
                height=panel_height,
                bgcolor="#26272b",
                border_radius=8,
                border=ft.border.all(1, "#3a3b3f"),
                padding=5,
                right=margin,
                top=top,
                shadow=ft.BoxShadow(blur_radius=14, spread_radius=1, color="#000000aa"),
            )
        else:
            cw = clamp_width if clamp_width is not None else (width if width is not None else 240.0)
            page_w = float(getattr(self.page, "width", 0) or 0)
            left = x
            if page_w and (left + cw + margin) > page_w:
                left = page_w - cw - margin
            left = max(margin, left)
            panel = ft.Container(
                content=content,
                width=width,
                height=panel_height,
                bgcolor="#26272b",
                border_radius=8,
                border=ft.border.all(1, "#3a3b3f"),
                padding=5,
                left=left,
                top=top,
                shadow=ft.BoxShadow(blur_radius=14, spread_radius=1, color="#000000aa"),
            )
        backdrop = ft.GestureDetector(
            on_tap=lambda _e: _close(),
            on_secondary_tap=lambda _e: _close(),
            content=ft.Container(expand=True, bgcolor=ft.Colors.TRANSPARENT),
        )
        root = ft.Stack([backdrop, panel], expand=True)
        holder["root"] = root
        self.page.overlay.append(root)
        # Close if the window is resized/moved so the popup doesn't get stranded.
        _prev_resize = getattr(self.page, "on_resized", None)

        def _on_resize(_ev):
            _close()           # restores _prev_resize via the holder
            if callable(_prev_resize):
                try:
                    # the steam tab-strip hook is async — a bare call would
                    # just create a never-awaited coroutine
                    if asyncio.iscoroutinefunction(_prev_resize):
                        self.page.run_task(_prev_resize, _ev)
                    else:
                        _prev_resize(_ev)
                except Exception:
                    pass

        holder["prev_resize"] = _prev_resize
        holder["hook"] = _on_resize
        self.page.on_resized = _on_resize
        self.page.update()
        return _close

    def _menu_item(self, label: str, checked: bool | None, on_click, close) -> ft.Container:
        """A single context-menu row. checked=None → no checkbox; True/False → checkbox."""
        controls: list[ft.Control] = []
        if checked is not None:
            controls.append(ft.Icon(
                ft.Icons.CHECK_BOX if checked else ft.Icons.CHECK_BOX_OUTLINE_BLANK,
                size=14,
                color=_TOGGLE_ON if checked else _TEXT_FAINT,
            ))
        controls.append(ft.Text(label, size=12, color=_TEXT_PRIMARY, no_wrap=True))

        def _click(_e):
            if callable(close):
                close()
            if callable(on_click):
                on_click()

        return ft.Container(
            content=ft.Row(controls, spacing=7, tight=True, vertical_alignment=ft.CrossAxisAlignment.CENTER),
            padding=ft.padding.symmetric(horizontal=10, vertical=7),
            border_radius=5,
            on_click=_click,
            on_hover=lambda e: (
                setattr(e.control, "bgcolor", "#33343a" if e.data == "true" else ft.Colors.TRANSPARENT)
                or (e.control.update() if e.control.page else None)
            ),
        )

    def _open_context_menu(self, x: float, y: float, options: list[tuple]) -> None:
        """Open a compact context menu at (x, y). options: list of (label, checked|None, callback)."""
        # Fixed width sized to the longest label (a single short item stays compact).
        # CJK glyphs are ~2x the width of Latin, so measure per-character instead of
        # len()*constant — otherwise Chinese/Japanese/Korean labels get cut off.
        def _label_px(lbl: str) -> float:
            return sum(13.5 if ord(ch) > 0x2E7F else 6.6 for ch in lbl)

        longest_px = max((_label_px(lbl) for (lbl, *_rest) in options), default=66.0)
        has_check = any(opt[1] is not None for opt in options)
        has_trail = any(len(opt) > 3 and opt[3] is not None for opt in options)
        width = min(420.0, max(132.0, longest_px + (22.0 if has_check else 0.0)
                               + (28.0 if has_trail else 0.0) + 30.0))
        holder: dict = {}

        def _guard(fn):
            # Menu callbacks run inside flet's async machinery, which
            # swallows exceptions into never-retrieved futures — actions
            # then silently do nothing. Surface them in the app log.
            def _inner():
                try:
                    fn()
                except Exception:
                    import logging

                    logging.getLogger(__name__).exception(
                        "[OCR] context-menu action failed")
            return _inner

        def _close():
            holder.get("close", lambda: None)()

        rows = []
        for opt in options:
            lbl, checked, cb = opt[0], opt[1], opt[2]
            row = self._menu_item(lbl, checked, _guard(cb), _close)
            trail = opt[3] if len(opt) > 3 else None
            if trail is not None:
                # Trailing toggle icon on the same row (e.g. the region
                # lock beside "Set OCR region") — one line, two actions.
                t_on, t_cb = trail
                t_fn = _guard(t_cb)
                row.content.tight = False
                row.content.controls.append(ft.Container(expand=True))
                row.content.controls.append(ft.Container(
                    content=ft.Icon(
                        ft.Icons.LOCK if t_on else ft.Icons.LOCK_OPEN,
                        size=14,
                        color=_TOGGLE_ON if t_on else _TEXT_FAINT,
                    ),
                    padding=ft.padding.symmetric(horizontal=5, vertical=1),
                    border_radius=4,
                    on_click=lambda _e, f=t_fn: (_close(), f()),
                ))
            rows.append(row)
        close = self._open_popover_at(x, y, ft.Column(rows, spacing=1, tight=True), width=width)
        holder["close"] = close

    @staticmethod
    def _tap_xy(e) -> tuple[float, float]:
        return (
            float(getattr(e, "global_x", None) or 0.0),
            float(getattr(e, "global_y", None) or 0.0),
        )


    def _on_chat_scroll(self, e) -> None:
        """Track whether the user is at the bottom of the log. While they're scrolled
        up, stop following new messages and show the jump-to-latest button."""
        try:
            max_ext = float(getattr(e, "max_scroll_extent", 0) or 0)
            pixels = float(getattr(e, "pixels", 0) or 0)
        except Exception:
            return
        at_bottom = max_ext <= 0 or (max_ext - pixels) <= 48
        self._chat_following = at_bottom
        self._set_chat_jump_visible(not at_bottom)

    def _follow_chat_if_following(self) -> None:
        """Called after appending a message: scroll to the newest only if the user is
        still at the bottom; otherwise surface the jump button so they can catch up."""
        lv = self._chat_list_view
        if lv is None or not lv.page:
            return
        if self._chat_following:
            try:
                lv.scroll_to(offset=-1, duration=120)
            except Exception:
                pass
        else:
            self._set_chat_jump_visible(True)

    def _on_jump_to_latest(self, e=None) -> None:
        self._chat_following = True
        self._set_chat_jump_visible(False)
        lv = self._chat_list_view
        if lv is not None and lv.page:
            try:
                lv.scroll_to(offset=-1, duration=200)
            except Exception:
                pass

    def _set_chat_jump_visible(self, visible: bool) -> None:
        btn = getattr(self, "_chat_jump_btn", None)
        if btn is None or btn.visible == visible:
            return
        btn.visible = visible
        try:
            if btn.page:
                btn.update()
        except Exception:
            pass

    def _on_chat_filter_peer_click(self, e) -> None:
        self._filter_peer_lang_active = not self._filter_peer_lang_active
        self._refresh_filter_peer_btn()
        if callable(self.on_filter_peer_by_target_languages_change):
            self.on_filter_peer_by_target_languages_change(self._filter_peer_lang_active)

    def _refresh_filter_peer_btn(self) -> None:
        active = self._filter_peer_lang_active
        btn = self._filter_peer_btn
        btn.content.color = _RECV_COLOR if active else _TEXT_FAINT
        btn.bgcolor = "#2d1f33" if active else ft.Colors.TRANSPARENT
        btn.border = ft.border.all(1, _RECV_COLOR if active else "#3a3b3f")
        try:
            btn.update()
        except Exception:
            pass

    def set_filter_peer_by_target_languages(self, enabled: bool) -> None:
        self._filter_peer_lang_active = bool(enabled)
        self._refresh_filter_peer_btn()

    def _speaker_display_number(self, cluster_id: "int | tuple") -> int:
        """The Nth distinct speaker to APPEAR IN THE CHAT (r358).

        Internal cluster ids count every cluster ever opened, including ones
        the user never saw — audio that was language-filtered, suppressed as a
        hallucination, or merged away. That is why the first speaker of a fresh
        session could show up as "Speaker 2". The user is reading a chat log,
        so the number should count that.
        """
        numbers = getattr(self, "_speaker_display_numbers", None)
        if numbers is None:
            numbers = {}
            self._speaker_display_numbers = numbers
        if cluster_id not in numbers:
            numbers[cluster_id] = len(numbers) + 1
        return numbers[cluster_id]


    # ── Clipboard OCR paste (r515) ──────────────────────────────────────────
    def _ocr_paste_dir(self):
        from pathlib import Path as _P

        d = (_P.home() / "AppData" / "Local" / "puripuly-heart" / "ocr_paste")
        d.mkdir(parents=True, exist_ok=True)
        return d

    def paste_ocr_image(self) -> bool:
        """Ctrl+V on the Chat tab: OCR an image sitting in the clipboard.
        Returns True when an image was taken (so normal text paste still
        works for text clipboards). The picture is NEVER uploaded anywhere
        and the text is NEVER sent to the game."""
        if not getattr(self, "ocr_paste_chat", True):
            return False
        try:
            from PIL import ImageGrab
            grab = ImageGrab.grabclipboard()
        except Exception:
            return False
        if grab is None:
            return False
        path = None
        try:
            import time as _t
            from pathlib import Path as _P

            if isinstance(grab, list):          # copied file(s)
                for p in grab:
                    if str(p).lower().endswith(
                            (".png", ".jpg", ".jpeg", ".webp", ".bmp")):
                        path = str(p)
                        break
                if not path:
                    return False
            else:
                path = str(self._ocr_paste_dir() / f"paste-{int(_t.time()*1000)}.png")
                grab.save(path, "PNG")
        except Exception:
            logger.exception("[OCR] clipboard save failed")
            return False
        # r517: attach it to the composer as a small thumbnail — the read
        # happens on Enter, like sending any other message.
        pend = list(getattr(self, "_pending_paste", []) or [])
        if path not in pend:
            pend.append(path)
        self._pending_paste = pend[-4:]
        self._refresh_paste_strip()
        with contextlib.suppress(Exception):
            self._msg_input.focus()
        return True

    # ── Pasted-image attachment strip (r517) ────────────────────────────────
    def _build_paste_strip(self):
        """Thumbnail row above the message box; hidden until an image is
        pasted."""
        self._paste_thumbs = ft.Row(
            [], spacing=6, tight=True,
            vertical_alignment=ft.CrossAxisAlignment.CENTER)
        self._paste_strip = ft.Container(
            content=self._paste_thumbs, visible=False,
            padding=ft.padding.only(left=10, right=10, top=6),
            bgcolor=_BG_MAIN)
        return self._paste_strip

    def _refresh_paste_strip(self) -> None:
        strip = getattr(self, "_paste_strip", None)
        row = getattr(self, "_paste_thumbs", None)
        if strip is None or row is None:
            return
        paths = list(getattr(self, "_pending_paste", []) or [])
        row.controls = [self._paste_thumb(p) for p in paths]
        strip.visible = bool(paths)
        with contextlib.suppress(Exception):
            strip.update()

    def _paste_thumb(self, path: str):
        return ft.Container(
            content=ft.Stack([
                ft.Container(
                    content=ft.Image(src=path, width=54, height=54,
                                     fit=ft.ImageFit.COVER, border_radius=6),
                    border_radius=6, ink=True,
                    on_click=lambda e, p=path: self._preview_paste(p),
                    tooltip=t("dashboard.ocr.paste.thumb_tip",
                              default="Press Enter to read this image")),
                ft.Container(
                    content=ft.Icon(ft.Icons.CLOSE, size=11, color="#ffffff"),
                    bgcolor="#000000cc", border_radius=8, width=16, height=16,
                    alignment=ft.alignment.center, right=0, top=0, ink=True,
                    on_click=lambda e, p=path: self._drop_paste(p)),
            ]), width=58, height=58)

    def _preview_paste(self, path: str, alt: str = "") -> None:
        """Steam-style lightbox for a chat image: the picture at its real
        proportions, a ✕ in the card corner, and Copy image / Open file /
        Copy path pills. A click anywhere outside the card closes it.
        When a translated render exists, a toggle pill swaps between it and
        the untouched original."""
        overlay = getattr(self, "_img_viewer_overlay", None)
        if overlay is None:
            overlay = self._img_viewer_overlay = ft.Container(
                visible=False, expand=True)

        def _close(_e=None) -> None:
            overlay.visible = False
            with contextlib.suppress(Exception):
                self.page.update()

        def pill(icon, label, on_click):
            return ft.Container(
                content=ft.Row([
                    ft.Icon(icon, size=15, color=_TEXT_PRIMARY),
                    ft.Text(label, size=12.5, color=_TEXT_PRIMARY),
                ], spacing=6, tight=True),
                bgcolor="#2b2c30", border=ft.border.all(1, "#4b4c4f"),
                border_radius=8,
                padding=ft.padding.symmetric(horizontal=12, vertical=8),
                ink=True, on_click=on_click)

        pills = [
            pill(ft.Icons.COPY, t("dashboard.image.copy", default="Copy image"),
                 lambda e, p=path: self._copy_chat_image(p)),
            pill(ft.Icons.OPEN_IN_NEW,
                 t("dashboard.image.open", default="Open file"),
                 lambda e, p=path: self._launch_path(p)),
            pill(ft.Icons.LINK, t("dashboard.image.copy_path",
                                  default="Copy file path"),
                 lambda e, p=path: self._copy_chat_path(p)),
        ]

        def _card(iw, ih, img_ctrl):
            corner = [ft.Container(
                right=8, top=8, width=36, height=36,
                bgcolor="#26272b",
                border=ft.border.all(1, "#5a5b5f"),
                border_radius=8, ink=True,
                alignment=ft.alignment.center,
                content=ft.Icon(ft.Icons.CLOSE, size=20, color="#ffffff"),
                on_click=_close)]
            if alt:
                # r524 (user suggestion): the original/translated flip lives
                # as a swap icon next to the close button, not a bottom pill
                _is_tr = path.endswith("-tr.png")
                corner.append(ft.Container(
                    right=52, top=8, width=36, height=36,
                    bgcolor="#26272b",
                    border=ft.border.all(1, "#5a5b5f"),
                    border_radius=8, ink=True,
                    alignment=ft.alignment.center,
                    content=ft.Icon(ft.Icons.SYNC, size=19, color="#ffffff"),
                    tooltip=(t("dashboard.image.show_original",
                               default="Show original") if _is_tr else
                             t("dashboard.image.show_translated",
                               default="Show translation")),
                    on_click=lambda e, p=alt, a=path: self._preview_paste(
                        p, alt=a)))
            # r524: the card must be at least as wide as the pill row, or the
            # buttons clip off its right edge
            cw = max(iw, 440) + 28
            return ft.GestureDetector(
                on_tap=lambda e: None,          # clicks on the card don't close
                content=ft.Container(
                    width=cw, height=ih + 116,
                    bgcolor="#17181b", border=ft.border.all(1, "#4b4c4f"),
                    border_radius=10,
                    content=ft.Stack([
                        ft.Container(
                            padding=ft.padding.only(left=14, right=14,
                                                    top=50, bottom=14),
                            content=ft.Column([
                                img_ctrl,
                                ft.Row(pills, spacing=8, tight=True,
                                       alignment=ft.MainAxisAlignment.CENTER),
                            ], spacing=12, tight=True,
                               horizontal_alignment=ft.CrossAxisAlignment.CENTER)),
                        *corner,
                    ], expand=True)))

        iw, ih = 720, 460
        img = ft.Image(src=path, width=iw, height=ih, fit=ft.ImageFit.CONTAIN)
        with contextlib.suppress(Exception):
            # size the frame to the picture's real proportions (no letterbox)
            from PIL import Image as _PILImage

            w, h = _PILImage.open(path).size
            pw = int(getattr(self.page, "width", 0) or 1200)
            ph = int(getattr(self.page, "height", 0) or 800)
            scale = min((pw - 110) / w, (ph - 170) / h, 1.0)
            iw, ih = max(1, int(w * scale)), max(1, int(h * scale))
            img = ft.Image(src=path, width=iw, height=ih,
                           fit=ft.ImageFit.CONTAIN)
        overlay.content = ft.GestureDetector(
            on_tap=_close,
            content=ft.Container(bgcolor="#99000000", expand=True,
                                 alignment=ft.alignment.center,
                                 content=_card(iw, ih, img)))
        with contextlib.suppress(Exception):
            if overlay not in self.page.overlay:
                self.page.overlay.append(overlay)
            overlay.visible = True
            self.page.update()

    def _launch_path(self, path: str) -> None:
        with contextlib.suppress(Exception):
            import os as _os

            _os.startfile(path)          # default image viewer

    def _copy_chat_path(self, path: str) -> None:
        with contextlib.suppress(Exception):
            self.page.set_clipboard(path)
            self._notice_ocr_paste(t("dashboard.image.copied_path",
                                     default="Path copied"))

    def _copy_chat_image(self, path: str) -> None:
        """Put the picture itself on the clipboard, not just its path.
        r548: written in-process (CF_DIB) — the old PowerShell hop took a
        second, and a fast paste inside that window grabbed the PREVIOUS
        clipboard."""
        def _work() -> None:
            ok = False
            try:
                import ctypes
                import io as _io
                import time as _time

                from PIL import Image as _Img

                img = _Img.open(path).convert("RGB")
                buf = _io.BytesIO()
                img.save(buf, "BMP")
                data = buf.getvalue()[14:]        # drop BITMAPFILEHEADER
                # r636: typed bindings (see _typed_clipboard) - the untyped
                # windll path truncated the 64-bit HGLOBAL/pointer, GlobalLock
                # came back NULL and memmove raised AFTER EmptyClipboard had
                # already wiped the clipboard. The DIB block is built first
                # now, so nothing below can empty the clipboard and then fail.
                k32, u32 = _typed_clipboard()
                h = k32.GlobalAlloc(0x2042, len(data))
                if not h:
                    raise OSError("GlobalAlloc failed (error %d)"
                                  % ctypes.get_last_error())
                ptr = k32.GlobalLock(h)
                if not ptr:
                    err = ctypes.get_last_error()
                    k32.GlobalFree(h)
                    raise OSError("GlobalLock failed (error %d)" % err)
                ctypes.memmove(ptr, data, len(data))
                k32.GlobalUnlock(h)
                for _try in range(6):             # clipboard can be busy
                    if u32.OpenClipboard(None):
                        break
                    _time.sleep(0.05)
                else:
                    err = ctypes.get_last_error()
                    k32.GlobalFree(h)
                    raise OSError("clipboard busy (error %d)" % err)
                try:
                    u32.EmptyClipboard()
                    if not u32.SetClipboardData(8, h):    # CF_DIB
                        # the block is still ours until the clipboard takes it
                        err = ctypes.get_last_error()
                        k32.GlobalFree(h)
                        raise OSError("SetClipboardData failed (error %d)" % err)
                finally:
                    u32.CloseClipboard()
                ok = True
            except Exception as exc:
                # r636: loud - the silent suppress hid a copy that failed on
                # EVERY use for several builds behind the slow fallback
                logger.warning("Clipboard image copy failed in-process: %s", exc)
            if not ok:
                with contextlib.suppress(Exception):
                    import subprocess as _sp

                    ps = ("Add-Type -AssemblyName System.Windows.Forms; "
                          "Add-Type -AssemblyName System.Drawing; "
                          f"$img=[System.Drawing.Image]::FromFile('{path}'); "
                          "[System.Windows.Forms.Clipboard]::SetImage($img); "
                          "$img.Dispose()")
                    _sp.run(["powershell", "-NoProfile", "-STA", "-Command",
                             ps], check=True, creationflags=0x08000000,
                            timeout=20)
                    ok = True
            self._notice_ocr_paste(
                t("dashboard.image.copied", default="Image copied")
                if ok else
                t("dashboard.image.copy_failed", default="Could not copy that image"))

        import threading as _th

        _th.Thread(target=_work, daemon=True).start()

    def _drop_paste(self, path: str) -> None:
        pend = list(getattr(self, "_pending_paste", []) or [])
        self._pending_paste = [p for p in pend if p != path]
        with contextlib.suppress(Exception):
            from pathlib import Path as _P

            f = _P(path)
            if f.parent.name == "ocr_paste" and f.exists():
                f.unlink()      # our own temp copy — drop it with the chip
        self._refresh_paste_strip()

    def _ocr_auto_mode(self) -> bool:
        """True when the Target box reads "Auto Detect": the voice badge is
        on, or no partner language is pinned."""
        return bool(getattr(self, "_auto_detect_voice", False)
                    or not getattr(self, "_peer_source_lang_code", ""))

    def _submit_pending_paste(self) -> bool:
        """Enter/send with an attached image: hand it to the OCR module.
        Returns True when the send was consumed by an attachment."""
        pend = list(getattr(self, "_pending_paste", []) or [])
        if not pend:
            return False
        with contextlib.suppress(Exception):
            from puripuly_heart.core.ocr_module import (
                PASTE_MODULE_BUILD, installed_module_build, module_ready,
            )

            if module_ready() and installed_module_build() < PASTE_MODULE_BUILD:
                self._notice_ocr_paste(
                    t("dashboard.ocr.paste.needs_update",
                      default="Update the OCR module to read pasted images "
                              "(Settings → OCR module)."))
                return True
        if not getattr(self, "_ocr_running", False):
            # r519: a paste is a one-shot read — no need for live screen OCR.
            # Bring up the quiet reader (no capture, no overlay) on demand.
            ok = False
            if callable(getattr(self, "on_ocr_paste_reader", None)):
                with contextlib.suppress(Exception):
                    ok = bool(self.on_ocr_paste_reader())
            if not ok:
                self._notice_ocr_paste(
                    t("dashboard.ocr.paste.no_module",
                      default="The OCR module isn't installed — install it in "
                              "Settings to read pasted images."))
                return True
        import json as _json
        import uuid as _uuid

        queued = 0
        for path in pend:
            rid = _uuid.uuid4().hex
            with contextlib.suppress(Exception):
                import time as _time

                req = self._ocr_paste_dir().parent / "ocr_paste_req.jsonl"
                with open(req, "a", encoding="utf-8") as fh:
                    fh.write(_json.dumps({"path": path, "id": rid,
                                          "auto": self._ocr_auto_mode(),
                                          "ts": int(_time.time())},
                                         ensure_ascii=False) + "\n")
                queued += 1
                # the picture goes into the log right away as a reference;
                # the recognized text replaces the placeholder when it lands
                self._add_paste_placeholder(rid, path)
        self._pending_paste = []
        self._refresh_paste_strip()
        return True

    def _add_paste_placeholder(self, rid: str, path: str) -> None:
        if self._chat_list_view is None:
            return
        reg = getattr(self, "_paste_entries", None)
        if reg is None:
            reg = self._paste_entries = {}
        with contextlib.suppress(Exception):
            # r636: isolated like the finished entries (it is swapped out
            # whole on resolve, never mutated in place)
            entry = _IsolatedEntry(
                content=ft.Column([
                    ft.Row([
                        # r549: the head is built EXACTLY like the finished
                        # entry's, so the chip-OCR gap doesn't jump when
                        # processing completes
                        ft.Row([
                            *([ft.Text("[", size=10, color="#6ab7e8",
                                       weight=ft.FontWeight.W_600,
                                       opacity=0.65),
                               ft.Icon(ft.Icons.AUTO_AWESOME, size=10,
                                       color="#6ab7e8", opacity=0.65),
                               ft.Text("] ", size=10, color="#6ab7e8",
                                       weight=ft.FontWeight.W_600,
                                       opacity=0.65)]
                              if self._ocr_auto_mode() else
                              ([ft.Text(
                                  "[%s] " % getattr(
                                      self, "_peer_source_lang_code",
                                      "").split("-")[0].upper(),
                                  size=10, color="#6ab7e8", opacity=0.65,
                                  weight=ft.FontWeight.W_600)]
                               if getattr(self, "_peer_source_lang_code", "")
                               else [])),
                            ft.Text(t("dashboard.chat.received_ocr"),
                                    size=11, weight=ft.FontWeight.W_600,
                                    color="#6ab7e8"),
                        ], spacing=1, tight=True),
                        ft.Text(" " + t("dashboard.ocr.paste.reading",
                                        default="Transcribing..."),
                                size=11, color=_TEXT_FAINT, italic=True),
                    ], spacing=0, tight=True),
                    self._chat_image_thumb(path),
                ], spacing=4, tight=True),
                padding=ft.padding.only(left=10, top=6, bottom=6, right=8),
                border=ft.border.only(left=ft.BorderSide(2, "#6ab7e8")),
                margin=ft.margin.only(top=4))
            reg[rid] = (entry, path)
            self._chat_list_view.controls.append(entry)
            if self._chat_list_view.page:
                self._chat_list_view.update()
                self._follow_chat_if_following()
        # A reader that dies (or never starts) must not leave "Reading..."
        # spinning forever — give up loudly after a while.
        with contextlib.suppress(Exception):
            import threading as _th

            def _timeout(rid=rid) -> None:
                if rid in (getattr(self, "_paste_entries", None) or {}):
                    self.resolve_paste_entry(rid, "", "", "error")

            _t2 = _th.Timer(120.0, _timeout)
            # daemon, or the pending timer holds the whole PROCESS alive for
            # up to 2 minutes after the window closes (r521 zombie)
            _t2.daemon = True
            _t2.start()

    def _chat_image_thumb(self, path: str, alt: str = ""):
        """Small clickable picture used inside a chat entry. Sized to the
        picture's real proportions — a fixed box left a large empty gap under
        wide captures (CONTAIN letterboxing)."""
        iw, ih = 190, 110
        with contextlib.suppress(Exception):
            from PIL import Image as _PILImage

            w, h = _PILImage.open(path).size
            scale = min(280 / max(w, 1), 140 / max(h, 1), 1.0)
            iw, ih = max(1, int(w * scale)), max(1, int(h * scale))
        img = ft.Image(src=path, width=iw, height=ih,
                       fit=ft.ImageFit.CONTAIN, border_radius=6)
        state = {"cur": path, "alt": alt}

        def _flip_tip() -> str:
            return (t("dashboard.image.show_original", default="Show original")
                    if state["cur"].endswith("-tr.png") else
                    t("dashboard.image.show_translated",
                      default="Show translation"))

        def _flip(e) -> None:
            # r525 (user suggestion): flip the THUMBNAIL between the
            # translated render and the untouched original, in place
            state["cur"], state["alt"] = state["alt"], state["cur"]
            img.src = state["cur"]
            flip_btn.tooltip = _flip_tip()
            with contextlib.suppress(Exception):
                img.update()
                flip_btn.update()

        def _hover(e) -> None:
            # r544: a subtle tint marks the hovered picture (the old builds'
            # highlight), and the flip button reveals when a flip exists
            with contextlib.suppress(Exception):
                e.control.bgcolor = ("#2a5d8480" if e.data == "true" else None)
                e.control.update()
            if state["alt"]:
                flip_btn.visible = (e.data == "true")
                with contextlib.suppress(Exception):
                    flip_btn.update()

        flip_btn = ft.Container(
            visible=False, right=4, top=4, width=24, height=24,
            bgcolor="#000000aa", border_radius=6, ink=True,
            alignment=ft.alignment.center,
            content=ft.Icon(ft.Icons.SYNC, size=14, color="#ffffff"),
            tooltip=_flip_tip() if alt else "",
            on_click=_flip)
        def _open(e) -> None:
            # the pointer's "leave" never fires under the lightbox overlay,
            # which left the tint stuck — clear it on open
            with contextlib.suppress(Exception):
                wrap.bgcolor = None
                wrap.update()
            self._preview_paste(state["cur"], alt=state["alt"])

        body = ft.Stack([
            ft.Container(
                width=iw, height=ih,    # exact-fit: no stretch-width dead zone
                # no Material ink: its amber splash clashes with the theme —
                # the hover tint on the wrapper is the highlight
                content=img, border_radius=6, on_click=_open,
                tooltip=t("dashboard.ocr.paste.open_tip",
                          default="Click to view the pasted image")),
            flip_btn,
        ], width=iw, height=ih)
        wrap = ft.Container(content=body, width=iw, height=ih,
                            border_radius=6, on_hover=_hover)
        return ft.Row([wrap], tight=True)

    def resolve_paste_entry(self, rid: str, src: str, dst: str,
                            status: str = "", rendered: str = "",
                            colors: "list | None" = None,
                            colseg: "list | None" = None,
                            _item: "tuple | None" = None) -> bool:
        """The OCR result for a pasted image arrived: swap the placeholder for
        the finished entry (picture + recognized text + translation)."""
        # r635: entered from the OCR feed thread and the 120s Timer — the list
        # swap below must run on the page loop (single-writer rule). The entry
        # is claimed HERE, on the calling thread, so the bool reflects real
        # consumption: the timeout Timer and a late feed line racing for the
        # same id can't both report True (only the claimant's swap runs).
        if _item is None:
            reg = getattr(self, "_paste_entries", None) or {}
            _item = reg.pop(rid, None)
            if _item is None:
                return False
        if self._ui_hop(functools.partial(self.resolve_paste_entry, rid, src, dst, status,
                                          rendered=rendered, colors=colors, colseg=colseg,
                                          _item=_item)):
            return True
        entry, path = _item
        pos = None
        with contextlib.suppress(Exception):
            if entry in self._chat_list_view.controls:
                pos = self._chat_list_view.controls.index(entry)
                self._chat_list_view.controls.remove(entry)
        # r538 (user preference): the picture STAYS in the log even when
        # nothing was read or translated — a note under it says why, so a
        # bad read can always be re-cropped and pasted again.
        note = ""
        if status == "error":
            note = t("dashboard.ocr.paste.failed",
                     default="Could not read that image")
        elif status:
            note = t("dashboard.ocr.paste.empty",
                     default="No readable text in that image")
        if status or not (src or "").strip():
            src, dst = "", ""
        _shown, _alt = path, ""
        with contextlib.suppress(Exception):
            from pathlib import Path as _P

            if rendered and _P(rendered).exists():
                _shown, _alt = rendered, path
        _lines = len([l for l in (src or "").split("\n") if l.strip()])
        self.append_chat_entry(channel="ocr", source="ocr",
                               source_text=src, translated_text=dst,
                               image_path=_shown, image_alt=_alt,
                               collapse_text=bool(_lines >= 2),
                               insert_at=pos, ocr_note=note,
                               ocr_colors=colors, ocr_colseg=colseg)
        return True

    def _delete_evicted_paste_images(self, evicted: list) -> None:
        """Entries trimmed off the capped chat log take their temp pasted
        screenshots with them — only files under our own ocr_paste folder,
        never a user's original file pasted by path."""
        for c in evicted or []:
            with contextlib.suppress(Exception):
                tag = getattr(c, "data", None)
                if (isinstance(tag, tuple) and len(tag) >= 2
                        and tag[0] == "ocr_paste_img"):
                    from pathlib import Path as _P

                    for pth in tag[1:]:
                        if not pth:
                            continue
                        f = _P(pth)
                        if f.parent.name == "ocr_paste" and f.exists():
                            f.unlink()

    def _notice_ocr_paste(self, msg: str) -> None:
        with contextlib.suppress(Exception):
            if self.page:
                self.page.open(ft.SnackBar(ft.Text(msg)))

    def _clear_ocr_paste_temp(self) -> None:
        """Chat cleared -> the pasted screenshots that produced those entries
        are dead weight; drop them so the folder can't grow forever."""
        with contextlib.suppress(Exception):
            import shutil

            d = self._ocr_paste_dir()
            shutil.rmtree(d, ignore_errors=True)
        with contextlib.suppress(Exception):
            req = self._ocr_paste_dir().parent / "ocr_paste_req.jsonl"
            if req.exists():
                req.write_text("", encoding="utf-8")

    def _on_chat_clear(self, e) -> None:
        # r635: sync handler = executor thread; the list mutation goes to the loop
        if self._ui_hop(self._on_chat_clear, e):
            return
        if self._chat_list_view is None:
            return
        # r635: the hop above put this handler on the loop, so the temp-folder
        # wipe (rmtree + req-file truncate) goes to a worker — a fat ocr_paste
        # folder on a slow disk must not stall rendering
        import threading as _th

        _th.Thread(target=self._clear_ocr_paste_temp, daemon=True).start()
        self._chat_list_view.controls.clear()
        # r340: the speaker-tag registries point at those entries; without
        # this they keep dead controls for the rest of the session.
        self._speaker_tag_controls = {}
        self._speaker_tag_controls_by_name = {}
        # r358: and the numbering restarts, because an empty log showing
        # "Speaker 4" as its first line makes no sense to the person reading it.
        self._speaker_display_numbers = {}
        try:
            self._chat_list_view.update()
        except Exception:
            pass
        # Every match just ceased to exist; without this the counter keeps
        # advertising hits in messages that are gone.
        self._find_matches = []
        self._find_index = -1
        self._find_originals = {}
        # r636: the entries that carried highlights went with the log - nothing
        # left to push on the next _flush_find_highlights
        self._find_lit_entries = {}
        self._find_dirty_entries = {}
        self.refresh_find_for_chat_change()
        self._update_find_count()

    def _chat_reading_allowed(self, text: str, lang: str) -> bool:
        """Per-language chat reading preference (r284): a native reader hides
        the reading for their own language, keeps the rest."""
        try:
            from puripuly_heart.core.transliteration import reading_script_root

            root = reading_script_root(text or "", lang or "")
        except Exception:
            return True
        return {
            "zh": self._chat_show_pinyin,
            "ja": self._chat_show_romaji,
            "ko": self._chat_show_romaja,
        }.get(root, self._chat_show_latin)

    def _on_title_menu_tap(self, e) -> None:
        """Version-label menu: changelog / check for updates (r332).

        r334: changelog first — reading what changed is the common reason to
        open a menu hanging off the version label.
        """
        x, y = self._tap_xy(e)
        self._open_context_menu(
            x,
            y,
            [
                (t("dashboard.title_menu.changelog"), None,
                 lambda: self._invoke_optional("on_show_changelog")),
                (t("dashboard.title_menu.check_updates"), None,
                 lambda: self._invoke_optional("on_check_updates")),
                (t("dashboard.title_menu.settings"), None,
                 lambda: self._invoke_optional("on_open_settings_page")),
            ],
        )

    def _invoke_optional(self, attribute: str) -> None:
        callback = getattr(self, attribute, None)
        if callable(callback):
            with contextlib.suppress(Exception):
                callback()

    def _messages_showing_name(self, name: str) -> int:
        """How many chat entries currently display this name (r341).

        A named line with a cluster is registered in BOTH registries, so the
        two are merged on control identity before counting.
        """
        name = (name or "").strip()
        if not name:
            return 0
        seen: set[int] = set()

        def _collect(refs) -> None:
            for ref in refs or ():
                tag = ref()
                if tag is not None and tag.value == name:
                    seen.add(id(tag))

        _collect((getattr(self, "_speaker_tag_controls_by_name", None) or {}).get(name))
        for refs in (getattr(self, "_speaker_tag_controls", None) or {}).values():
            _collect(refs)
        return len(seen)

    def clear_speaker_name_tags(self, name: str, cluster_ids) -> None:
        """r345: a deleted voice's rendered lines drop back to anonymous —
        "deleting the name should clear it too". Cluster-bound tags return to
        their "Speaker N"; voiceprint-only lines have no number to return to
        and show the generic anonymous label."""
        name = (name or "").strip()
        if not name:
            return
        registry = getattr(self, "_speaker_tag_controls", None) or {}
        for cluster_id in cluster_ids or ():
            anon = t("dashboard.speaker_n").format(n=int(cluster_id))
            for ref in registry.get(int(cluster_id), []):
                tag = ref()
                if tag is not None and tag.value == name:
                    with contextlib.suppress(Exception):
                        tag.value = anon
                        tag.update()
        by_name = getattr(self, "_speaker_tag_controls_by_name", None) or {}
        unknown = t("dashboard.speaker_unknown")
        for ref in by_name.pop(name, []):
            tag = ref()
            if tag is not None and tag.value == name:
                with contextlib.suppress(Exception):
                    tag.value = unknown
                    tag.update()

    def _retro_label_speaker_tags(
        self, cluster_id: int, name: str, *, also_named: str = ""
    ) -> None:
        """Rewrite every rendered tag of this PERSON to the new name.

        r338: one person can hold several session clusters — the same voice
        over a Discord call and in-game lands in different clusters, and both
        get enrolled under one name. Relabelling only the clicked cluster left
        the other entries showing the old name — the user had one person
        named from four separate messages and only one of them updated.
        `also_named` is the name being replaced, so its other clusters follow.
        """
        registry = getattr(self, "_speaker_tag_controls", None)
        if not registry:
            return
        targets = {int(cluster_id)}
        lookup = getattr(self, "on_speaker_clusters_for_name", None)
        if callable(lookup):
            for candidate in (name, also_named):
                if not candidate:
                    continue
                with contextlib.suppress(Exception):
                    targets.update(int(c) for c in (lookup(candidate) or ()))
        for target in targets:
            live = []
            for ref in registry.get(target, []):
                tag = ref()
                if tag is None:
                    continue  # r340: entry was cleared or trimmed away
                live.append(ref)
                with contextlib.suppress(Exception):
                    tag.value = name
                    tag.update()
            if target in registry:
                registry[target] = live
        # r339: lines that arrived with no cluster are keyed on the identity.
        by_name = getattr(self, "_speaker_tag_controls_by_name", None)
        if by_name:
            moved = []
            for candidate in (name, also_named):
                if candidate and candidate in by_name:
                    moved.extend(by_name.pop(candidate))
            live = []
            for ref in moved:
                tag = ref()
                if tag is None:
                    continue
                live.append(ref)
                with contextlib.suppress(Exception):
                    tag.value = name
                    tag.update()
            if live:
                by_name.setdefault(name, []).extend(live)

    def _open_speaker_name_dialog(
        self,
        cluster_id: int,
        current_label: str,
        *,
        known_name: str = "",
        tag_control: object = None,
        embedding: object = None,
    ) -> None:
        """Name (enroll) or rename the voice behind a chat entry's tag (r318).

        r339: `known_name` comes straight from the rendered line, so a
        recognised voice with no session cluster (cluster_id -1) can still be
        renamed.

        r341: renaming is identity-wide, which is catastrophic when THIS line
        was misidentified — renaming one wrong line swept the real person's
        history, and typing an existing name merged two people's voiceprints
        permanently. The dialog now states how many messages it will touch,
        offers "only this speaker" (detach + enroll separately) when a session
        cluster exists, and turns Save into an explicit Merge with a warning
        when the typed name already belongs to someone.
        """
        if self.page is None:
            return
        # r380: ONLY the name the line actually showed. There used to be a
        # fallback here that asked the registry for the cluster's name whenever
        # the line had none — but a cluster keeps the name of whoever was
        # matched in it earlier, and the matcher deliberately WITHHOLDS that
        # name from a voice that does not resemble the person well enough
        # (see STICKY_NAME_THRESHOLD). So the fallback only ever fired in the
        # one case where guessing is wrong: it re-proposed a name the matcher
        # had just refused, on a line the chat had shown as "Speaker N".
        #
        # Pre-filling it is not cosmetic — pressing Save would merge this voice
        # into that person's stored identity, which is the catastrophe r341's
        # merge warning exists to prevent, except silently, because the dialog
        # looks like it is confirming a name rather than creating one.
        known_name = (known_name or "").strip()

        def _variant_count(name: str) -> int:
            counter = getattr(self, "on_speaker_variant_count", None)
            if callable(counter):
                with contextlib.suppress(Exception):
                    return int(counter(name) or 0)
            return 0

        affected = self._messages_showing_name(known_name) if known_name else 0

        name_field = ft.TextField(
            value=known_name,
            hint_text=t("dashboard.speaker_name_dialog.hint"),
            autofocus=True,
            dense=True,
        )
        # r342: each option is a short label + a wrapping grey description —
        # single-line radio labels were getting cut off at the dialog edge,
        # and "Only this speaker" said nothing about what it does.
        def _scope_option(value: str, label: str, description: str) -> ft.Control:
            texts = ft.Column(
                [
                    ft.Text(label, size=13, no_wrap=False),
                    ft.Text(description, size=11, color="#8a8d91", no_wrap=False),
                ],
                spacing=0,
                tight=True,
            )

            def _pick(_e=None) -> None:
                scope.value = value
                with contextlib.suppress(Exception):
                    scope.update()
                _refresh_merge_state()

            return ft.Row(
                [
                    ft.Radio(value=value),
                    ft.GestureDetector(
                        content=texts,
                        on_tap=_pick,
                        mouse_cursor=ft.MouseCursor.CLICK,
                        expand=True,
                    ),
                ],
                vertical_alignment=ft.CrossAxisAlignment.START,
                spacing=4,
            )

        scope_options = [
            _scope_option(
                "all",
                t("dashboard.speaker_name_dialog.scope_all", name=known_name),
                t(
                    "dashboard.speaker_name_dialog.scope_all_desc",
                    count=max(affected, 1),
                ),
            ),
        ]
        if cluster_id >= 0:
            # Splitting needs a session cluster to re-enroll from; a pure
            # voiceprint line has none, so the choice is hidden there.
            scope_options.append(
                _scope_option(
                    "one",
                    t("dashboard.speaker_name_dialog.scope_one", name=known_name),
                    t(
                        "dashboard.speaker_name_dialog.scope_one_desc",
                        name=known_name,
                    ),
                )
            )
        if known_name and cluster_id >= 0:
            # r345: un-name THIS speaker. The line goes back to "Speaker N";
            # the person's saved voice is untouched (delete lives in the
            # manager, one link away).
            scope_options.append(
                _scope_option(
                    "clear",
                    t("dashboard.speaker_name_dialog.scope_clear"),
                    t(
                        "dashboard.speaker_name_dialog.scope_clear_desc",
                        name=known_name,
                    ),
                )
            )
        if tag_control is not None:
            # r342: cosmetic relabel of exactly this line — nothing is saved,
            # so a later real rename may repaint it. Meant for screenshots.
            scope_options.append(
                _scope_option(
                    "message",
                    t("dashboard.speaker_name_dialog.scope_message"),
                    t("dashboard.speaker_name_dialog.scope_message_desc"),
                )
            )
        scope = ft.RadioGroup(
            value="all",
            content=ft.Column(scope_options, spacing=6, tight=True),
            visible=bool(known_name),
        )
        merge_warning = ft.Text(
            "", size=11, color="#c8a44a", no_wrap=False, visible=False
        )
        save_button = ft.TextButton(t("common.save"))

        def _refresh_merge_state(_e=None) -> None:
            typed = (name_field.value or "").strip()
            target_variants = (
                _variant_count(typed) if typed and typed != known_name else 0
            )
            merging = target_variants > 0 and not (
                scope.visible and scope.value == "message"
            ) and not (scope.visible and scope.value == "clear")
            if merging:
                only_this = bool(scope.visible and scope.value == "one")
                if not known_name or only_this:
                    # r344: an anonymous speaker (or an explicit split) being
                    # given a saved person's name is ADDITIVE — one voiceprint
                    # joins them. The full merge warning read as a refusal,
                    # especially when no visible line carried the name.
                    merge_warning.value = t(
                        "dashboard.speaker_name_dialog.add_warning",
                        name=typed,
                        existing=target_variants,
                    )
                    save_button.text = t(
                        "dashboard.speaker_name_dialog.add_button"
                    )
                else:
                    merge_warning.value = t(
                        "dashboard.speaker_name_dialog.merge_warning",
                        name=typed,
                        existing=target_variants,
                        moving=max(_variant_count(known_name), 1),
                    )
                    save_button.text = t(
                        "dashboard.speaker_name_dialog.merge_button"
                    )
            else:
                save_button.text = t("common.save")
            merge_warning.visible = merging
            with contextlib.suppress(Exception):
                merge_warning.update()
                save_button.update()

        name_field.on_change = _refresh_merge_state
        scope.on_change = _refresh_merge_state

        def _close(_e=None) -> None:
            dialog.open = False
            with contextlib.suppress(Exception):
                self.page.update()

        def _save(_e=None) -> None:
            if scope.visible and scope.value == "clear":
                # r345: unbind the cluster and drop its rendered lines back
                # to the anonymous label. Runs before the typed-name checks —
                # clearing does not care what is in the field.
                detach = getattr(self, "on_detach_speaker_cluster", None)
                if callable(detach):
                    with contextlib.suppress(Exception):
                        detach(cluster_id)
                anon = t("dashboard.speaker_n").format(n=cluster_id)
                registry = getattr(self, "_speaker_tag_controls", None) or {}
                for ref in registry.get(cluster_id, []):
                    tag = ref()
                    if tag is not None:
                        with contextlib.suppress(Exception):
                            tag.value = anon
                            tag.update()
                _close()
                return
            name = (name_field.value or "").strip()
            if not name or name == known_name:
                _close()
                return
            if scope.visible and scope.value == "message":
                # Repaint exactly the clicked line; registries and the voice
                # store are untouched.
                if tag_control is not None:
                    with contextlib.suppress(Exception):
                        tag_control.value = name
                        tag_control.update()
                _close()
                return
            only_this = bool(scope.visible and scope.value == "one")
            if known_name and not only_this:
                rename = getattr(self, "on_rename_speaker", None)
                if callable(rename):
                    with contextlib.suppress(Exception):
                        rename(known_name, name)
                self._retro_label_speaker_tags(
                    cluster_id, name, also_named=known_name
                )
                _close()
                return
            # New enrollment, or an explicit "this is a different person":
            # detach the cluster from its current name FIRST, so the named
            # person's voiceprints are never touched by this correction.
            if only_this:
                detach = getattr(self, "on_detach_speaker_cluster", None)
                if callable(detach):
                    with contextlib.suppress(Exception):
                        detach(cluster_id)
            enroll = getattr(self, "on_enroll_speaker", None)
            if callable(enroll) and cluster_id >= 0:
                with contextlib.suppress(Exception):
                    enroll(cluster_id, name)
            elif embedding is not None:
                # r352: the app declined to place this voice, so there is no
                # cluster to enroll — name the message's own voiceprint. This
                # is the whole point of the chip on an unidentified line.
                by_print = getattr(self, "on_enroll_speaker_voiceprint", None)
                if callable(by_print):
                    with contextlib.suppress(Exception):
                        by_print(embedding, name)
            self._retro_label_speaker_tags(cluster_id, name, also_named="")
            _close()

        def _open_manager(_e=None) -> None:
            _close()
            callback = getattr(self, "on_open_voice_manager", None)
            if callable(callback):
                with contextlib.suppress(Exception):
                    callback()

        manage_link = ft.GestureDetector(
            content=ft.Text(
                t("dashboard.speaker_name_dialog.manage_link"),
                size=11,
                color="#48a495",
            ),
            on_tap=_open_manager,
            mouse_cursor=ft.MouseCursor.CLICK,
        )

        policy_rows: list[ft.Control] = []
        if known_name:
            _muted0, _plang0 = (False, "")
            _get_pol = getattr(self, "on_get_speaker_policy", None)
            if callable(_get_pol):
                with contextlib.suppress(Exception):
                    _muted0, _plang0 = _get_pol(known_name)

            def _on_mute_change(e):
                cb = getattr(self, "on_set_speaker_policy", None)
                if callable(cb):
                    with contextlib.suppress(Exception):
                        cb(known_name, muted=bool(e.control.value))

            def _on_plang_change(e):
                cb = getattr(self, "on_set_speaker_policy", None)
                if callable(cb):
                    with contextlib.suppress(Exception):
                        cb(known_name, language=str(e.control.value or ""))

            policy_rows.append(ft.Checkbox(
                label=t("dashboard.speaker_policy.mute"),
                value=bool(_muted0), on_change=_on_mute_change))
            policy_rows.append(ft.Dropdown(
                label=t("dashboard.speaker_policy.primary_lang"),
                value=_plang0 or "",
                dense=True, text_size=12,
                tooltip=t("dashboard.speaker_policy.primary_lang.tooltip"),
                options=[ft.dropdown.Option(
                             "", t("dashboard.speaker_policy.any_lang"))]
                        + [ft.dropdown.Option(cc, language_name(cc))
                           for cc in ("en", "zh-CN", "ja", "ko", "es", "ru",
                                      "fr", "de", "pt", "id", "vi", "th")],
                on_change=_on_plang_change))

        name_field.on_submit = _save
        save_button.on_click = _save
        _refresh_merge_state()
        dialog = ft.AlertDialog(
            modal=True,
            title=ft.Text(t("dashboard.speaker_name_dialog.title"), size=14),
            content=ft.Container(
                content=ft.Column(
                    [name_field, scope, merge_warning, *policy_rows,
                     manage_link],
                    spacing=8,
                    tight=True,
                ),
                width=400,
            ),
            actions=[
                ft.TextButton(t("common.cancel"), on_click=_close),
                save_button,
            ],
        )
        self.page.open(dialog)

    def append_chat_entry(
        self,
        *,
        channel: str,
        source: str,
        source_text: str,
        translated_text: str,
        src_lang_hint: str = "",
        speaker_name: str = "",
        speaker_cluster_id: int = -1,
        speaker_embedding: object = None,
        speaker_label: str = "",
        image_path: str = "",
        image_alt: str = "",
        collapse_text: bool = False,
        insert_at: "int | None" = None,
        ocr_note: str = "",
        ocr_colors: "list | None" = None,
        ocr_colseg: "list | None" = None,
        timestamp_override: str = "",
    ) -> None:
        if self._chat_list_view is None:
            return
        import datetime as _dt
        timestamp = timestamp_override or _dt.datetime.now().strftime("%H:%M")
        is_peer = channel == "peer"
        is_ocr = channel == "ocr"
        mirror = self.on_chat_entry_mirror
        if callable(mirror) and insert_at is None and not image_path and not is_ocr:
            with contextlib.suppress(Exception):
                mirror(
                    channel=channel,
                    source_text=source_text,
                    translated_text=translated_text,
                    time=timestamp,
                    speaker=speaker_name,
                )
        if is_ocr:
            label_color = "#6ab7e8"  # light blue — OCR capture entries
            direction = t("dashboard.chat.received_ocr")
        else:
            label_color = _RECV_COLOR if is_peer else _SENT_COLOR
            direction = (t("dashboard.chat.received") if is_peer
                         else t("dashboard.chat.sent"))
        # Determine source/target language for transliteration. The hint is
        # the translator-DETECTED language (e.g. DeepL saw Japanese) — it
        # beats every configured guess.
        from puripuly_heart.core.transliteration import sniff_translit_language
        if is_ocr:
            # OCR can't know the speaker's language — sniff the SCRIPT of
            # the captured text. Guessing from configured languages sent
            # Chinese through the Japanese romaji engine ('你是在香港吗' →
            # '?? zaiHonkon ?': kakasi read 香港 as kanji, ?? = unmapped).
            src_lang = sniff_translit_language(source_text or "")
            tgt_lang = self._source_lang_code  # translated into user's lang
        elif is_peer:
            src_lang = src_lang_hint or self._peer_source_lang_code
            # Any-language mode: voice auto-detect, or TRANS off (r309 stopped
            # filtering then, so a pinned language no longer means much).
            _any_language = bool(
                getattr(self, "_auto_detect_voice", False) or not self.is_translation_on
            )
            if not src_lang_hint and _any_language:
                # Auto detect voice: trust the text's script, NOT the pinned
                # code. Passing the pinned language as the sniff fallback
                # returned it verbatim for latin text — English lines were
                # tagged [ZH] and routed through Chinese reading treatment
                # (same trap the overlay path fixed in r280).
                src_lang = sniff_translit_language(source_text or "", "") or "en"
            tgt_lang = self._effective_peer_target_lang_code()  # always has a value
        else:
            src_lang = src_lang_hint or self._source_lang_code
            tgt_lang = self._target_lang_code

        _TRANSLIT_COLOR = "#5ba8a0"
        content_rows: list[ft.Control] = []
        has_translation = bool(source_text and translated_text and source_text.strip() != translated_text.strip())

        # Log romanization follows the display toggle (show_*) only — the chatbox
        # The in-app log has its OWN format ("Chat log" in the options menu),
        # independent of what the chatbox sends to VRChat.
        _fmt = str(getattr(self, "_chat_log_format", "orig_read_trans"))
        if _fmt not in ("orig_trans", "orig_read_trans", "read_trans",
                        "read_only", "trans_only"):
            _fmt = "orig_read_trans"
        _inc_src = _fmt in ("orig_trans", "orig_read_trans")
        _read_only = _fmt == "read_only"
        _want_read = _fmt in ("orig_read_trans", "read_trans", "read_only")
        # r548/r552 (user): OCR entries follow the Chat log FORMAT alone —
        # "Original + Pinyin + Translation" means pinyin shows, "Original +
        # Translation" means it doesn't (the r550 extra gate on the display
        # toggle hid pinyin the format asked for)
        _want_romaji = _want_pinyin = _want_latin = _want_read
        _pairs = None
        if (is_ocr and image_path and translated_text
                and "\n" in (source_text or "")):
            _sl = (source_text or "").split("\n")
            _dl = (translated_text or "").split("\n")
            if len(_sl) == len(_dl):
                _pairs = list(zip(_sl, _dl))
        if _pairs is not None:
            # r526: interleave per line — original with its translation right
            # under it, reading first when the log format wants one — instead
            # of a source wall followed by a translation wall
            for _pi, (_s, _d) in enumerate(_pairs):
                _s, _d = _s.strip(), _d.strip()
                _lc = (ocr_colors[_pi] if ocr_colors and _pi < len(ocr_colors)
                       and ocr_colors[_pi] else "")
                if not _s and not _d:
                    continue
                # r527: romanize the CJK RUNS inside the line and keep the
                # rest in place — the shared gate needs MOSTLY-CJK text, so
                # mixed roster lines ("[tag] name 01:25") never got readings
                import re as _re

                def _read_run(m):
                    r = transliterate_for_language(
                        m.group(0), src_lang,
                        show_pinyin=_want_pinyin,
                        show_romaji=_want_romaji,
                        show_latin=_want_latin)
                    return (r or m.group(0)).strip()

                def _read_of(txt):
                    try:
                        return _re.sub("[一-鿿぀-ヿ가-힯]+", _read_run, txt)
                    except Exception:
                        return txt

                _segs = (ocr_colseg[_pi]
                         if ocr_colseg and _pi < len(ocr_colseg) else None)
                # tolerate both [src, color] pairs and [src, dst, color]
                if _segs:
                    _segs = [(seg[0], (seg[1] if len(seg) > 2 else ""),
                              seg[-1]) for seg in _segs]
                if _segs and any(c for _s3, _d3, c in _segs):
                    # r545: ALL trio lines render from the same segments, so
                    # the tag color rides the reading, the original and the
                    # translation alike — and spacing comes from the joins
                    if (_want_read and _s
                            and self._chat_reading_allowed(_s, src_lang)):
                        _rd = [( _read_of(_s3), c) for _s3, _d3, c in _segs]
                        if " ".join(r for r, _c in _rd) != _s:
                            # r547 (user): no italics on the OCR reading line
                            content_rows.append(ft.Text(size=11,
                                spans=[ft.TextSpan(str(r) + " ",
                                    style=ft.TextStyle(
                                        color=(c or _TRANSLIT_COLOR)))
                                    for r, c in _rd]))
                    if _s and (_inc_src or not _d or _d == _s):
                        content_rows.append(ft.Text(size=13, spans=[
                            ft.TextSpan(str(_s3) + " ",
                                style=ft.TextStyle(
                                    color=(c or _lc or _TEXT_FAINT)))
                            for _s3, _d3, c in _segs]))
                    if _d and _d != _s and not _read_only:
                        _dsegs = [(_d3 or _s3, c) for _s3, _d3, c in _segs]
                        content_rows.append(ft.Text(size=13,
                            weight=ft.FontWeight.W_500, spans=[
                                ft.TextSpan(str(t3) + " ",
                                    style=ft.TextStyle(
                                        color=(c or _TEXT_PRIMARY)))
                                for t3, c in _dsegs]))
                else:
                    if (_want_read and _s
                            and self._chat_reading_allowed(_s, src_lang)):
                        with contextlib.suppress(Exception):
                            _tl = _read_of(_s)
                            if _tl and _tl != _s:
                                content_rows.append(ft.Text(
                                    _tl, size=11, color=_TRANSLIT_COLOR))
                    if _s and (_inc_src or not _d or _d == _s):
                        content_rows.append(ft.Text(_s, size=13,
                                                    color=_lc or _TEXT_FAINT))
                    if _d and _d != _s and not _read_only:
                        content_rows.append(ft.Text(
                            _d, size=13, color=_TEXT_PRIMARY,
                            weight=ft.FontWeight.W_500))
                content_rows.append(ft.Container(height=3))
        elif has_translation:
            translit_src = "" if not self._chat_reading_allowed(source_text, src_lang) else transliterate_for_language(
                source_text, src_lang, show_pinyin=_want_pinyin, show_romaji=_want_romaji, show_latin=_want_latin
            )
            translit_tgt = "" if not self._chat_reading_allowed(translated_text, tgt_lang) else transliterate_for_language(
                translated_text, tgt_lang, show_pinyin=_want_pinyin, show_romaji=_want_romaji, show_latin=_want_latin
            )
            # Source text with optional transliteration (if source is CJK)
            if translit_src and _inc_src:
                content_rows.append(ft.Text(translit_src, size=11, color=_TRANSLIT_COLOR, italic=True))
            if _inc_src:
                content_rows.append(ft.Text(source_text.strip(), size=12, color=_TEXT_FAINT))
            # Translation block: pinyin/romaji above, then translation text
            if translit_tgt and (translit_tgt != translit_src or not _inc_src):
                content_rows.append(ft.Text(translit_tgt, size=11, color=_TRANSLIT_COLOR, italic=True))
            if _read_only:
                # Reading only: keep just the translit lines; fall back to the
                # translation when nothing was romanizable at all.
                if not content_rows:
                    content_rows.append(ft.Text(translated_text.strip(), size=13, color=_TEXT_PRIMARY, weight=ft.FontWeight.W_500))
            else:
                content_rows.append(ft.Text(translated_text.strip(), size=13, color=_TEXT_PRIMARY, weight=ft.FontWeight.W_500))
        elif translated_text:
            translit = "" if not self._chat_reading_allowed(translated_text, tgt_lang) else transliterate_for_language(
                translated_text, tgt_lang, show_pinyin=_want_pinyin, show_romaji=_want_romaji, show_latin=_want_latin
            )
            if translit:
                content_rows.append(ft.Text(translit, size=11, color=_TRANSLIT_COLOR, italic=True))
            content_rows.append(ft.Text(translated_text.strip(), size=13, color=_TEXT_PRIMARY, weight=ft.FontWeight.W_500))
        elif is_ocr and image_path and not source_text.strip():
            # r537/r538: nothing was read or translated — the picture stays
            # in the log with the reason underneath instead of an OCR dump,
            # an empty row, or (worst) discarding the image behind a banner
            content_rows.append(ft.Text(
                ocr_note or t("dashboard.ocr.paste.nothing_foreign",
                              default="No foreign text found to translate."),
                size=11.5, color=_TEXT_FAINT, italic=True))
        elif is_ocr and (ocr_colors or ocr_colseg) and (source_text or "").strip():
            # r540/r546: transcript mode keeps each line's original colors —
            # per-SEGMENT when the module supplied them (a mixed row's tag
            # stays green even though the row as a whole probes neutral)
            for _i, _ln in enumerate((source_text or "").split("\n")):
                if not _ln.strip():
                    continue
                _segs = (ocr_colseg[_i]
                         if ocr_colseg and _i < len(ocr_colseg) else None)
                if _segs:
                    _segs = [(seg[0], seg[-1]) for seg in _segs]
                if _segs and any(c for _t2, c in _segs):
                    content_rows.append(ft.Text(size=13, spans=[
                        ft.TextSpan(str(_t2) + " ",
                                    style=ft.TextStyle(
                                        color=(c or _TEXT_PRIMARY)))
                        for _t2, c in _segs]))
                else:
                    _c = (ocr_colors[_i] if ocr_colors
                          and _i < len(ocr_colors)
                          and ocr_colors[_i] else _TEXT_PRIMARY)
                    content_rows.append(ft.Text(_ln.strip(), size=13,
                                                color=_c))
        else:
            content_rows.append(ft.Text(source_text.strip(), size=13, color=_TEXT_PRIMARY))

        # Header: "Sent 16:37" — plus the detected language for received
        # entries while voice auto-detect is on ("Received [ZH] 16:37"), since
        # what the recognizer heard isn't obvious in that mode. Uses the
        # translator-detected hint when available, script sniff otherwise
        # (src_lang already resolved that way above).
        # r360: EVERY received line gets a chip. It either names someone or
        # says it does not know — a line must not look like a different kind of
        # message just because its audio was too poor to identify anyone.
        # (r352 required a voiceprint here, which dropped faint lines back to a
        # bare "Received" header once r360's quality gate started withholding
        # prints.)
        _speaker_tagged = is_peer and not is_ocr
        _speaker_nameable = bool(
            speaker_name or speaker_cluster_id >= 0 or speaker_embedding is not None
        )
        # r322 (user suggestion): when a line has a speaker identity, the name
        # IS the header — "Alex 02:14" instead of "Received · Alex 02:14".
        # Color still carries the direction, and only peer lines get names.
        if _speaker_tagged:
            header_cells = []
        else:
            header_cells = [
                ft.Text(direction, size=11, color=label_color, weight=ft.FontWeight.W_700),
            ]
        if (
            is_peer
            and not is_ocr
            and src_lang
            and bool(
                getattr(self, "_auto_detect_voice", False) or not self.is_translation_on
            )
        ):
            # r534 (user suggestion): the chip leads the header, with a
            # space — "[JA] Speaker 1", not "[JA]Speaker 1"
            header_cells.insert(0, ft.Text(
                f"[{src_lang.split('-')[0].upper()}] ",
                size=10, color=label_color, weight=ft.FontWeight.W_600,
                opacity=0.65,
            ))
        elif is_ocr:
            # r522/r534: the chip leads the header. r541: it reflects the LIVE
            # Target state — the Auto Detect star when no partner language is
            # pinned, else the pinned (or sniffed) language, even on entries
            # where nothing was read ("[ZH] OCR" + "no foreign text").
            _chip_lang = src_lang or (
                "" if self._ocr_auto_mode()
                else getattr(self, "_peer_source_lang_code", ""))
            if self._ocr_auto_mode():
                # r542: bracketed like the language chips — "[✦] OCR"
                header_cells.insert(0, ft.Row([
                    ft.Text("[", size=10, color=label_color,
                            weight=ft.FontWeight.W_600, opacity=0.65),
                    ft.Icon(ft.Icons.AUTO_AWESOME, size=10,
                            color=label_color, opacity=0.65),
                    ft.Text("] ", size=10, color=label_color,
                            weight=ft.FontWeight.W_600, opacity=0.65),
                ], spacing=1, tight=True))
            elif _chip_lang:
                header_cells.insert(0, ft.Text(
                    f"[{_chip_lang.split('-')[0].upper()}] ",
                    size=10, color=label_color, weight=ft.FontWeight.W_600,
                    opacity=0.65,
                ))
        if _speaker_tagged:
            # r318 speaker tag (r322: now the header itself). Named voices
            # show their name; anonymous ones a localized "Speaker N".
            # Tapping names the voice (chat entries have no other click
            # affordance by design — the whole log sits in a SelectionArea
            # and right-click belongs to Flutter's native copy menu).
            if speaker_name:
                tag_text = speaker_name
            elif speaker_cluster_id >= 0:
                tag_text = t("dashboard.speaker_n").format(
                    n=self._speaker_display_number(speaker_cluster_id)
                )
            elif speaker_label:
                # told apart by the speech recognizer (no voiceprint): a
                # stable number for this session, but nothing to name
                tag_text = t("dashboard.speaker_n").format(
                    n=self._speaker_display_number(("label", speaker_label))
                )
            else:
                # Identified as somebody, just not as anybody known.
                tag_text = t("dashboard.speaker_unknown")
            _tag_color = label_color
            if speaker_name and callable(self.on_speaker_in_room):
                try:
                    if self.on_speaker_in_room(speaker_name):
                        # corroborated by the VRChat room roster — the
                        # in-game presence green
                        _tag_color = "#7a9e6e"
                except Exception:
                    pass
            tag_control = ft.Text(
                tag_text,
                size=11,
                color=_tag_color,
                weight=ft.FontWeight.W_700,
            )
            # r357/r360: three cases, and the tooltip should tell the truth
            # about which one this is — nothing to attach a name to at all,
            # nameable but unnamed, or already named.
            if not _speaker_nameable and speaker_label and not speaker_name:
                _tag_tooltip = t("dashboard.tooltip.speaker_recognizer")
            elif not _speaker_nameable:
                _tag_tooltip = t("dashboard.tooltip.speaker_unidentifiable")
            elif not speaker_name and speaker_cluster_id < 0:
                _tag_tooltip = t("dashboard.tooltip.speaker_unknown")
            else:
                _tag_tooltip = t("dashboard.tooltip.speaker_tag")
            if speaker_cluster_id >= 0:
                # r321: remember rendered tags so naming a voice retro-labels
                # every line already on screen (previously old lines kept
                # "Speaker N" forever, which read as "the save didn't work").
                registry = getattr(self, "_speaker_tag_controls", None)
                if registry is None:
                    registry = {}
                    self._speaker_tag_controls = registry
                # r340: weak, so a trimmed or cleared entry takes its tag with
                # it instead of leaking for the session.
                registry.setdefault(speaker_cluster_id, []).append(
                    weakref.ref(tag_control)
                )
            if speaker_name:
                # r339: a recognised voice can arrive with NO session cluster
                # (match() returns -1 for a pure voiceprint hit). Those tags
                # were registered nowhere, so a later rename left them showing
                # the old name. Key them on the identity instead.
                by_name = getattr(self, "_speaker_tag_controls_by_name", None)
                if by_name is None:
                    by_name = {}
                    self._speaker_tag_controls_by_name = by_name
                by_name.setdefault(speaker_name, []).append(
                    weakref.ref(tag_control)
                )
            header_cells.append(
                ft.GestureDetector(
                    content=ft.Container(
                        content=tag_control,
                        tooltip=_tag_tooltip,
                    ),
                    # r339: clickable whenever there is something to name —
                    # a cluster to enroll, OR an identity to rename.
                    on_tap=(
                        (lambda e, cid=speaker_cluster_id, current=tag_text,
                                known=speaker_name, tag=tag_control,
                                print_=speaker_embedding:
                            self._open_speaker_name_dialog(
                                cid, current, known_name=known, tag_control=tag,
                                embedding=print_))
                        # r360: only when a name has somewhere to go.
                        if _speaker_nameable
                        else None
                    ),
                    mouse_cursor=(
                        ft.MouseCursor.CLICK
                        if _speaker_nameable
                        else ft.MouseCursor.BASIC
                    ),
                )
            )
        header_cells.append(ft.Text(f" {timestamp}", size=11, color=_TEXT_FAINT))
        header = ft.Row(
            header_cells,
            spacing=0,
            tight=True,
        )

        # If a pending sent entry exists and this is a self-channel result, update it in-place
        if not is_peer and not is_ocr and self._pending_sent_col is not None:
            self._pending_version += 1  # cancel timeout
            col = self._pending_sent_col
            self._pending_sent_col = None
            col.controls.clear()
            col.controls.extend([header, *content_rows])
            _find_dirty = True
            self._last_chat_content_col = col
            try:
                # r636: the pending entry is isolated - a list-level update
                # no longer sees the rewritten column; update the column
                if col.page:
                    col.update()
                self._follow_chat_if_following()
            except Exception:
                pass
            if _find_dirty:
                self.refresh_find_for_chat_change()
            return

        if image_path:
            # r518: pasted-image entries keep the picture as a reference
            with contextlib.suppress(Exception):
                if collapse_text and content_rows:
                    # r524: a dense capture (rosters, certificates) used to
                    # flood the log — the translated image IS the content, so
                    # the text folds behind a small expander. r553: the
                    # open/closed state survives a settings re-render.
                    _n = len([l for l in (source_text or "").split("\n")
                              if l.strip()])
                    _xs = getattr(self, "_ocr_expand_state", None)
                    if _xs is None:
                        _xs = self._ocr_expand_state = {}
                    _open0 = bool(_xs.get(image_path))
                    _body = ft.Column(content_rows, spacing=1, tight=True,
                                      visible=_open0)
                    _lbl = ft.Text(
                        (t("dashboard.ocr.paste.hide_text",
                           default="Hide text") if _open0 else
                         t("dashboard.ocr.paste.show_text", n=str(_n),
                           default=f"Show text ({_n} lines)")),
                        size=11, color=_TEXT_FAINT, italic=True)

                    def _tgl(e, _b=_body, _l=_lbl, _n=_n,
                             _key=image_path, _xs=_xs):
                        _b.visible = not _b.visible
                        _xs[_key] = _b.visible
                        _l.value = (t("dashboard.ocr.paste.hide_text",
                                      default="Hide text") if _b.visible else
                                    t("dashboard.ocr.paste.show_text",
                                      n=str(_n),
                                      default=f"Show text ({_n} lines)"))
                        with contextlib.suppress(Exception):
                            _l.update()
                            _b.update()

                    _toggle = ft.Container(content=_lbl, ink=True,
                                           on_click=_tgl,
                                           padding=ft.padding.symmetric(
                                               vertical=2))
                    content_rows = [_toggle, _body]
                content_rows = [self._chat_image_thumb(image_path, image_alt),
                                *content_rows]
        # r636: isolated - the chat Column's diff walk stops at the entry (see
        # _IsolatedEntry); anything changed INSIDE later must update itself
        entry = _IsolatedEntry(
            content=ft.Column(
                [header, *content_rows],
                spacing=1,
                tight=True,
            ),
            padding=ft.padding.only(left=10, top=6, bottom=6, right=8),
            # NOTE: no border_radius — a non-uniform border (left only) combined with a
            # border_radius makes Flutter flash the rounded-rect bounds of every entry
            # during scroll repaints (the faint boxes). Square entries avoid that.
            border=ft.border.only(left=ft.BorderSide(2, label_color)),
            margin=ft.margin.only(top=4),
        )
        self._last_chat_content_col = entry.content  # track for extra-language appends
        # r371: a stable key per entry, so find can scroll to the match.
        self._chat_entry_seq += 1
        entry.key = f"chatentry-{self._chat_entry_seq}"
        if image_path:
            # r520: so the temp screenshots can be deleted when this entry
            # scrolls out of the capped log (or on Clear chat)
            entry.data = ("ocr_paste_img", image_path, image_alt)
        if is_ocr and image_path:
            # r550 (user expectation): remember how to rebuild this entry so
            # a Chat log format change re-renders it IMMEDIATELY
            import weakref as _wr

            reg = getattr(self, "_ocr_repaint_reg", None)
            if reg is None:
                reg = self._ocr_repaint_reg = []
            reg.append((_wr.ref(entry), dict(
                channel=channel, source=source, source_text=source_text,
                translated_text=translated_text,
                src_lang_hint=src_lang_hint, image_path=image_path,
                image_alt=image_alt, collapse_text=collapse_text,
                ocr_note=ocr_note, ocr_colors=ocr_colors,
                ocr_colseg=ocr_colseg, timestamp_override=timestamp)))
            del reg[:-60]
        if insert_at is not None:
            # r522: a resolved paste keeps its placeholder's position instead
            # of jumping below whatever logged while it was reading
            idx = max(0, min(int(insert_at), len(self._chat_list_view.controls)))
            self._chat_list_view.controls.insert(idx, entry)
        else:
            self._chat_list_view.controls.append(entry)
        if len(self._chat_list_view.controls) > CHAT_MAX_ENTRIES:
            evicted = self._chat_list_view.controls[:20]
            del self._chat_list_view.controls[:20]
            self._delete_evicted_paste_images(evicted)
        try:
            self._chat_list_view.update()
            self._follow_chat_if_following()
        except Exception:
            pass
        self.refresh_find_for_chat_change()

    def append_extra_chat_lines(self, extra_pairs: list[tuple[str, str]]) -> None:
        """Append extra-language translation lines to the most recent chat entry."""
        col = getattr(self, "_last_chat_content_col", None)
        if col is None or self._chat_list_view is None:
            return
        _TRANSLIT_COLOR = "#5ba8a0"
        # Log romanization follows the display toggle (show_*) only — the chatbox
        # "Output Format" (send_*) shapes the VRChat message, not the in-app log.
        _want_romaji = self.show_romaji
        _want_pinyin = self.show_pinyin
        _want_latin = self.show_latin
        for lang_code, text in extra_pairs:
            if not text.strip():
                continue
            translit = "" if not self._chat_reading_allowed(text, lang_code) else transliterate_for_language(
                text, lang_code, show_pinyin=_want_pinyin, show_romaji=_want_romaji, show_latin=_want_latin
            )
            if translit:
                col.controls.append(ft.Text(translit, size=11, color=_TRANSLIT_COLOR, italic=True))
            col.controls.append(ft.Text(text.strip(), size=13, color=_TEXT_PRIMARY, weight=ft.FontWeight.W_500))
        try:
            # r636: the lines arrive as their own UI event after the entry was
            # drawn, so this stays a separate update - but of the entry's
            # column only (isolated entry: the list walk can't see inside,
            # and it cost a second 18 ms walk of the whole log)
            col.update()
            self._follow_chat_if_following()
        except Exception:
            pass

    # ── Submit / input ───────────────────────────────────────────────────────

        self.refresh_find_for_chat_change()
    def _on_submit(self, text: str):
        # r635: Enter/Send arrive on an executor thread; the pending echo
        # mutates the mounted chat list, so run the whole thing on the loop
        if self._ui_hop(self._on_submit, text):
            return
        self.set_display_text(text, language_code=self._source_lang_code)
        if self._chat_list_view is not None and self._show_pending_echo:
            import datetime as _dt
            timestamp = _dt.datetime.now().strftime("%H:%M")
            pending_text = ft.Text(text.strip(), size=13, color=_TEXT_FAINT, italic=True)
            pending_col = ft.Column(
                [
                    ft.Row(
                        [
                            ft.Text(t("dashboard.chat.sent"), size=11, color=_SENT_COLOR, weight=ft.FontWeight.W_700),
                            ft.Text(f" {timestamp}", size=11, color=_TEXT_FAINT),
                        ],
                        spacing=0, tight=True,
                    ),
                    pending_text,
                ],
                spacing=1, tight=True,
            )
            if (self.is_translation_on
                    and getattr(self, "_unified_translation", True)
                    and not self._peer_source_lang_code
                    and self._same_lang_family(self._target_lang_code, self._source_lang_code)):
                # r635: nothing will be translated — say why right under the
                # echo instead of letting it read like a normal send. Only for
                # the case the hint describes (partner on Auto Detect, TRANS
                # on): a deliberately same-language partner or TRANS off sends
                # raw text for a different, legitimate reason.
                pending_col.controls.append(ft.Text(
                    t("dashboard.chat.same_language_hint"),
                    size=10, color=_TOGGLE_WARNING, italic=True))
            # r636: isolated too - it is rewritten in place on finalize and
            # by the timeout below, both of which update pending_col itself
            entry = _IsolatedEntry(
                content=pending_col,
                padding=ft.padding.only(left=10, top=6, bottom=6, right=8),
                # No border_radius — see the note on the finalized entry above (avoids
                # the faint per-entry boxes flashing during scroll).
                border=ft.border.only(left=ft.BorderSide(2, _SENT_COLOR)),
                margin=ft.margin.only(top=4),
            )
            self._last_chat_content_col = pending_col
            self._chat_entry_seq += 1
            entry.key = f"chatentry-{self._chat_entry_seq}"
            self._chat_list_view.controls.append(entry)
            if len(self._chat_list_view.controls) > CHAT_MAX_ENTRIES:
                del self._chat_list_view.controls[:20]
            # The user just sent a message — always jump to the bottom and resume
            # following, even if they were scrolled up reading history.
            self._chat_following = True
            self._set_chat_jump_visible(False)
            try:
                self._chat_list_view.update()
                self._follow_chat_if_following()
            except Exception:
                pass
            self.refresh_find_for_chat_change()
            self._pending_sent_col = pending_col
            self._pending_sent_text = pending_text
            self._pending_version += 1
            version = self._pending_version

            async def _timeout():
                import asyncio as _asyncio
                await _asyncio.sleep(6)
                if self._pending_version != version or self._pending_sent_col is not pending_col:
                    return
                self._pending_sent_col = None
                pending_col.controls.append(
                    ft.Text(
                        t("dashboard.chat.translation_failed"),
                        color="#e05050", size=11, italic=True,
                    )
                )
                pending_text.color = "#888888"
                try:
                    # r636: isolated entry - the column must push its own
                    # new line and the greyed echo
                    if pending_col.page:
                        pending_col.update()
                except Exception:
                    pass

            if self.page:
                self.page.run_task(_timeout)
        if self.on_send_message:
            self.on_send_message("You", text)

    def _on_msg_input_submit(self, e) -> None:
        # r517: an attached pasted image is what Enter sends (to the local OCR
        # reader — never to VRChat); typed text sends as usual.
        if self._submit_pending_paste():
            return
        text = (e.control.value or "").strip()
        if text:
            self._sent_undo.remember(text)
            e.control.value = ""
            try:
                e.control.update()
            except Exception:
                pass
            self._on_submit(text)

    def _on_send_btn_click(self, _e) -> None:
        if not hasattr(self, "_msg_input"):
            return
        if self._submit_pending_paste():
            return
        text = (self._msg_input.value or "").strip()
        if text:
            self._sent_undo.remember(text)
            self._msg_input.value = ""
            try:
                self._msg_input.update()
            except Exception:
                pass
            self._on_submit(text)

    def _set_message_input_focused(self, focused: bool) -> None:
        self._message_input_focused = bool(focused)

    def undo_last_send(self) -> None:
        """Ctrl+Z: put the message just sent back in the input box of the
        active chat tab (see sent_text_undo)."""
        if getattr(self, "_chat_tab", "") == "steam":
            undo = getattr(self._steam_view, "undo_last_send", None)
            if callable(undo):
                undo()
            return
        if not self._message_input_focused or not hasattr(self, "_msg_input"):
            return
        if self.page is None or not self._sent_undo.armed:
            return
        self.page.run_task(restore_after_native_undo, self._msg_input, self._sent_undo)

    # ── Find in chat (r371) ──────────────────────────────────────────────────
    def open_find_bar(self) -> None:
        """Ctrl+F. Pressing it again arms a retype over the existing query."""
        if self._find_bar is None:
            return
        self._find_bar.visible = True
        self._find_visible = True
        self._safe_update(self._find_bar)
        try:
            self._find_field.focus()
        except Exception:
            pass
        existing = getattr(self._find_field, "value", "") or ""
        if existing.strip():
            # A browser selects the query here so the next keystroke replaces
            # it. Flet cannot select text in a field, so the REPLACEMENT is
            # reproduced instead of the highlight: see _on_find_query_change.
            self._find_replace_armed = True
            self._find_replace_base = existing
            self._run_find(existing)

    def close_find_bar(self) -> bool:
        """True when it actually closed, so Esc can fall through otherwise."""
        if not self._find_visible or self._find_bar is None:
            return False
        self._clear_find_highlights()
        self._find_matches = []
        self._find_index = -1
        self._find_query = ""
        self._find_bar.visible = False
        self._find_visible = False
        self._find_replace_armed = False
        if self._find_count is not None:
            self._find_count.value = ""
        self._safe_update(self._find_bar)
        self._flush_find_highlights()
        return True

    def is_find_bar_open(self) -> bool:
        return bool(self._find_visible)

    def _safe_update(self, control) -> None:
        if control is None:
            return
        try:
            if getattr(control, "page", None) is not None:
                control.update()
        except Exception:
            pass

    def _on_find_query_change(self, e) -> None:
        raw = getattr(e.control, "value", "") or ""
        if self._find_replace_armed:
            self._find_replace_armed = False
            base = self._find_replace_base
            # Typed (or pasted) onto the end of the armed query: drop the old
            # one and keep only what was just entered, which is what typing
            # over a selection does.
            if base and raw.startswith(base) and len(raw) > len(base):
                raw = raw[len(base):]
                try:
                    e.control.value = raw
                    self._safe_update(e.control)
                except Exception:
                    pass
        self._run_find(raw)

    def refresh_find_for_chat_change(self) -> None:
        """Re-run the open search because the chat changed underneath it.

        Called wherever messages are added, replaced or cleared. Cheap: the log
        is capped, so this walks a bounded number of entries. Keeps the current
        match and does not scroll — see r376.
        """
        if not self._find_visible:
            return
        if not self._find_query:
            # Nothing searched yet, but stale highlights could still be sitting
            # on controls that were just replaced.
            self._clear_find_highlights()
            self._flush_find_highlights()
            return
        try:
            self._run_find(self._find_query, keep_position=True, scroll=False)
        except Exception:
            pass

    def _on_find_field_blur(self, e=None) -> None:
        # Clicking away cancels the armed retype; otherwise the next keystroke
        # after coming back would eat a query the user never meant to replace.
        self._find_replace_armed = False

    def _on_find_submit(self, e) -> None:
        self.find_next()
        # Without this, Enter works once: the field gives up focus on submit
        # and every later Enter goes nowhere.
        try:
            self._find_field.focus()
        except Exception:
            pass

    def _on_find_next(self, e=None) -> None:
        self.find_next()

    def _on_find_prev(self, e=None) -> None:
        self.find_prev()

    def _on_find_close(self, e=None) -> None:
        self.close_find_bar()

    @staticmethod
    def _find_walk_texts(node, depth: int = 0):
        """Every ft.Text under `node`, in the order it is laid out."""
        if node is None or depth > 30:
            return
        if isinstance(node, ft.Text):
            yield node
            return
        for attr in ("content", "controls"):
            child = getattr(node, attr, None)
            if isinstance(child, (list, tuple)):
                for item in child:
                    yield from DashboardView._find_walk_texts(item, depth + 1)
            elif child is not None:
                yield from DashboardView._find_walk_texts(child, depth + 1)

    def _find_iter_texts(self):
        lv = self._chat_list_view
        if lv is None:
            return
        for entry in list(getattr(lv, "controls", []) or []):
            for text in self._find_walk_texts(entry):
                yield entry, text

    def _clear_find_highlights(self) -> None:
        for control, original in list(self._find_originals.values()):
            try:
                control.value = original
                control.spans = []
            except Exception:
                pass
        self._find_originals = {}
        # r636: the entries that carried those highlights need their own
        # update now (isolated) - queue them for the next flush
        lit = getattr(self, "_find_lit_entries", None)
        if lit:
            dirty = getattr(self, "_find_dirty_entries", None)
            if dirty is None:
                dirty = self._find_dirty_entries = {}
            dirty.update(lit)
        self._find_lit_entries = {}

    def _flush_find_highlights(self) -> None:
        """r636: chat entries are isolated Containers, so the list-level
        update that used to follow a highlight change no longer reaches the
        Text controls inside them. Push every entry whose texts changed since
        the last flush - one page.update for all of them, evicted (unmounted)
        entries skipped."""
        dirty = getattr(self, "_find_dirty_entries", None)
        if not dirty:
            return
        self._find_dirty_entries = {}
        self._update_together(*dirty.values())

    def _run_find(
        self, query: str, *, keep_position: bool = False, scroll: bool = True
    ) -> None:
        previous_index = self._find_index
        self._clear_find_highlights()
        query = (query or "").strip()
        self._find_query = query
        self._find_matches = []
        self._find_index = -1
        if not query:
            self._update_find_count()
            self._flush_find_highlights()
            return

        lowered = query.lower()
        for entry, text in self._find_iter_texts():
            value = getattr(text, "value", None) or ""
            if not value:
                continue
            haystack = value.lower()
            needle = lowered
            if len(haystack) != len(value):
                # Lowering changed the length (it does for some alphabets), so
                # offsets into it no longer address the original. Match exactly
                # rather than slice the wrong characters.
                haystack, needle = value, query
            at = haystack.find(needle)
            while at != -1:
                self._find_matches.append((entry, text, at, at + len(needle)))
                at = haystack.find(needle, at + len(needle))

        if self._find_matches:
            if keep_position and 0 <= previous_index < len(self._find_matches):
                # A message arrived underneath an open search: stay where the
                # user was rather than leaping to the newest hit.
                self._find_index = previous_index
            else:
                # Start on the newest hit: a chat is read from the bottom, and
                # the first match is usually far above what the user is looking
                # at.
                self._find_index = len(self._find_matches) - 1
        self._refresh_find_view(scroll=scroll)

    def find_next(self) -> None:
        self._find_step(1)

    def find_prev(self) -> None:
        self._find_step(-1)

    def _find_step(self, delta: int) -> None:
        if not self._find_matches:
            return
        # Enter may reach us from the field's on_submit AND from the page
        # keyboard handler. Which one fires is a Flet detail, so both are wired
        # and a single keypress is collapsed here -- the two arrive within a
        # millisecond or so of each other, far tighter than anyone can press.
        # Only the SAME direction is collapsed: one keypress delivered twice
        # is two identical steps a millisecond apart, whereas next-then-prev is
        # two intents however fast they arrive.
        now = time.monotonic()
        if delta == self._find_last_delta and now - self._find_last_step < 0.05:
            return
        self._find_last_step = now
        self._find_last_delta = delta
        self._find_index = (self._find_index + delta) % len(self._find_matches)
        self._refresh_find_view()

    def _refresh_find_view(self, *, scroll: bool = True) -> None:
        self._apply_find_highlights()
        self._update_find_count()
        self._flush_find_highlights()
        if scroll:
            self._scroll_to_current_match()

    def _apply_find_highlights(self) -> None:
        self._clear_find_highlights()
        grouped: dict = {}
        for position, (_entry, text, start, end) in enumerate(self._find_matches):
            grouped.setdefault(id(text), (text, [], _entry))[1].append((start, end, position))

        # r636: isolated entries - remember which entry each highlighted Text
        # sits in, so _flush_find_highlights can update exactly those
        lit = getattr(self, "_find_lit_entries", None)
        if lit is None:
            lit = self._find_lit_entries = {}
        dirty = getattr(self, "_find_dirty_entries", None)
        if dirty is None:
            dirty = self._find_dirty_entries = {}
        for control, ranges, entry in grouped.values():
            original = getattr(control, "value", None) or ""
            if not original:
                continue
            self._find_originals[id(control)] = (control, original)
            lit[id(entry)] = entry
            dirty[id(entry)] = entry
            spans = []
            cursor = 0
            for start, end, position in sorted(ranges):
                if start > cursor:
                    spans.append(ft.TextSpan(original[cursor:start]))
                current = position == self._find_index
                spans.append(
                    ft.TextSpan(
                        original[start:end],
                        ft.TextStyle(
                            bgcolor=_FIND_CURRENT_BG if current else _FIND_MATCH_BG,
                            color=_FIND_CURRENT_FG if current else None,
                            weight=ft.FontWeight.W_600 if current else None,
                        ),
                    )
                )
                cursor = end
            if cursor < len(original):
                spans.append(ft.TextSpan(original[cursor:]))
            control.value = ""
            control.spans = spans

    def _update_find_count(self) -> None:
        if self._find_count is None:
            return
        total = len(self._find_matches)
        if not self._find_query:
            self._find_count.value = ""
        elif not total:
            self._find_count.value = "0/0"
        else:
            self._find_count.value = f"{self._find_index + 1}/{total}"
        self._safe_update(self._find_count)

    def _scroll_to_current_match(self) -> None:
        if not (0 <= self._find_index < len(self._find_matches)):
            return
        entry = self._find_matches[self._find_index][0]
        key = getattr(entry, "key", None)
        if not key or self._chat_list_view is None:
            return
        try:
            self._chat_list_view.scroll_to(key=str(key), duration=200)
        except Exception:
            pass

    def handle_message_input_tab_key(self) -> bool:
        # r510: Tab used to swap Your/Target language while the message box
        # was focused — too easy to hit by accident mid-conversation, and the
        # visible swap button already does it. Tab is inert now.
        return False

    def _on_swap_hover(self, e) -> None:
        pass  # hover effect removed with text label

    # ── Preset tab handlers ──────────────────────────────────────────────────

    def _on_preset_tab_click(self, index: int) -> None:
        if index == self._active_preset:
            return
        # Save current state back to preset data
        self._stash_active_preset()
        # Load new preset
        self._active_preset = index
        preset = self._preset_data[index]
        self._source_lang_code = preset["source"]
        targets = preset.get("targets", ["en"])
        self._target_lang_code = targets[0] if targets else "en"
        self._extra_target_lang_codes = list(targets[1:])
        self._peer_source_lang_code = preset.get("peer_source", "")
        self._peer_target_lang_code = preset.get("peer_target", "")
        self._extra_peer_source_lang_codes = list(preset.get("peer_src_extras", []))
        self._extra_peer_target_lang_codes = list(preset.get("peer_tgt_extras", []))
        with contextlib.suppress(Exception):
            self._rebuild_extra_peer_src_rows()
            self._rebuild_extra_peer_tgt_rows()
        # Unified view: the (hidden) text target mirrors the partner's language.
        self._apply_unified_target_sync()
        self._update_input_font()
        self._refresh_language_panel()
        self._refresh_language_rows()
        self._notify_language_change()

    def _on_add_extra_target(self, _=None) -> None:
        if len(self._extra_target_lang_codes) >= self._MAX_EXTRA_LANGS:
            return
        self._extra_target_lang_codes.append("ja")
        self._rebuild_extra_tgt_rows()
        self._notify_language_change()

    def _on_remove_extra_target(self, idx: int) -> None:
        if 0 <= idx < len(self._extra_target_lang_codes):
            del self._extra_target_lang_codes[idx]
        self._rebuild_extra_tgt_rows()
        self._notify_language_change()

    def _on_add_extra_peer_target(self, _=None) -> None:
        if len(self._extra_peer_target_lang_codes) >= self._MAX_EXTRA_LANGS:
            return
        self._extra_peer_target_lang_codes.append("ja")
        self._rebuild_extra_peer_tgt_rows()
        self._notify_language_change()

    def _on_remove_extra_peer_target(self, idx: int) -> None:
        if 0 <= idx < len(self._extra_peer_target_lang_codes):
            del self._extra_peer_target_lang_codes[idx]
        self._rebuild_extra_peer_tgt_rows()
        self._notify_language_change()

    def _rebuild_extra_tgt_rows(self) -> None:
        """Rebuild the dynamic extra target language rows from _extra_target_lang_codes."""
        _BTN_SLOT = 22
        rows: list[ft.Control] = []
        translit_cols: list[ft.Column] = []
        for i, lang_code in enumerate(self._extra_target_lang_codes):
            lbl = ft.Text(language_name(lang_code), size=12, color=_TEXT_MUTED, no_wrap=True,
                          overflow=ft.TextOverflow.ELLIPSIS, text_align=ft.TextAlign.CENTER, expand=True)
            arrow = ft.Icon(ft.Icons.CHEVRON_RIGHT, size=12, color=_TEXT_FAINT)
            card = ft.Container(
                content=ft.Row([lbl, arrow], spacing=2, vertical_alignment=ft.CrossAxisAlignment.CENTER),
                bgcolor="#2b2d30", border_radius=6, border=ft.border.all(1, "#3f4246"),
                padding=ft.padding.symmetric(horizontal=8, vertical=5), expand=True,
                tooltip=self._lang_card_tooltip(lang_code, kind="target"),
                on_click=lambda _, idx=i: self._open_extra_target_dialog(idx),
                on_hover=lambda e, l=lbl: (
                    setattr(l, "color", _TOGGLE_ON if e.data == "true" else _TEXT_MUTED)
                    or (l.update() if l.page else None)
                ),
            )
            minus = ft.Container(
                content=ft.Icon(ft.Icons.REMOVE_CIRCLE_OUTLINE, size=14, color=_TEXT_FAINT),
                on_click=lambda _, idx=i: self._on_remove_extra_target(idx),
                tooltip=t("dashboard.tooltip.remove_target"), width=_BTN_SLOT,
            )
            card_row = ft.Row([card, minus], spacing=4, vertical_alignment=ft.CrossAxisAlignment.CENTER)
            translit_col = self._build_translit_col(lang_code)
            translit_cols.append(translit_col)
            rows.append(ft.Column([card_row, translit_col], spacing=3, horizontal_alignment=ft.CrossAxisAlignment.STRETCH))
        self._extra_tgt_translit_cols = translit_cols
        self._extra_tgt_rows_col.controls = rows
        try:
            if self._extra_tgt_rows_col.page:
                self._extra_tgt_rows_col.update()
        except Exception:
            pass
        self._refresh_auto_translit()

    def _rebuild_extra_peer_tgt_rows(self) -> None:
        """Rebuild the dynamic extra peer target language rows from _extra_peer_target_lang_codes."""
        _BTN_SLOT = 22
        rows: list[ft.Control] = []
        translit_cols: list[ft.Column] = []
        for i, lang_code in enumerate(self._extra_peer_target_lang_codes):
            lbl = ft.Text(language_name(lang_code), size=12, color=_TEXT_MUTED, no_wrap=True,
                          overflow=ft.TextOverflow.ELLIPSIS, text_align=ft.TextAlign.CENTER, expand=True)
            arrow = ft.Icon(ft.Icons.CHEVRON_RIGHT, size=12, color=_TEXT_FAINT)
            card = ft.Container(
                content=ft.Row([lbl, arrow], spacing=2, vertical_alignment=ft.CrossAxisAlignment.CENTER),
                bgcolor="#2b2d30", border_radius=6, border=ft.border.all(1, "#3f4246"),
                padding=ft.padding.symmetric(horizontal=8, vertical=5), expand=True,
                tooltip=self._lang_card_tooltip(lang_code, kind="peer_target"),
                on_click=lambda _, idx=i: self._open_extra_peer_target_dialog(idx),
                on_hover=lambda e, l=lbl: (
                    setattr(l, "color", _TOGGLE_ON if e.data == "true" else _TEXT_MUTED)
                    or (l.update() if l.page else None)
                ),
            )
            minus = ft.Container(
                content=ft.Icon(ft.Icons.REMOVE_CIRCLE_OUTLINE, size=14, color=_TEXT_FAINT),
                on_click=lambda _, idx=i: self._on_remove_extra_peer_target(idx),
                tooltip=t("dashboard.tooltip.remove_peer_target"), width=_BTN_SLOT,
            )
            card_row = ft.Row([card, minus], spacing=4, vertical_alignment=ft.CrossAxisAlignment.CENTER)
            translit_col = self._build_translit_col(lang_code)
            translit_cols.append(translit_col)
            rows.append(ft.Column([card_row, translit_col], spacing=3, horizontal_alignment=ft.CrossAxisAlignment.STRETCH))
        self._extra_peer_tgt_translit_cols = translit_cols
        self._extra_peer_tgt_rows_col.controls = rows
        try:
            if self._extra_peer_tgt_rows_col.page:
                self._extra_peer_tgt_rows_col.update()
        except Exception:
            pass

    def _on_add_alt_source(self, _=None) -> None:
        if self._alt_source_lang_code is not None:
            return
        self._alt_source_lang_code = "ko" if self._source_lang_code != "ko" else "ja"
        self._refresh_alt_source()
        self._notify_language_change()

    def _on_remove_alt_source(self, _=None) -> None:
        if self._alt_source_lang_code is None:
            return
        self._alt_source_lang_code = None
        self._refresh_alt_source()
        self._notify_language_change()

    def _refresh_alt_source(self) -> None:
        alt = self._alt_source_lang_code
        self._alt_src_lang_card.content.controls[0].value = language_name(alt) if alt else ""
        self._alt_src_lang_card.tooltip = language_name(alt) if alt else None
        self._alt_src_row.visible = alt is not None
        self._src_plus_btn.visible = alt is None
        for ctrl in (self._alt_src_row, self._src_plus_btn, self._alt_src_lang_card):
            try:
                ctrl.update()
            except Exception:
                pass

    def _open_alt_source_dialog(self, _=None):
        modal = LanguageModal(page=self.page, languages=self._LANG_OPTIONS, on_select=self._on_alt_source_select)
        modal.open(current=self._alt_source_lang_code or "ko", recent=self._recent_source_langs)

    def _on_alt_source_select(self, lang_code: str) -> None:
        # selecting alt source also activates it as the current source
        old = self._source_lang_code
        self._source_lang_code, self._alt_source_lang_code = lang_code, old
        self._add_to_recent(lang_code, is_source=True)
        self._update_input_font()
        self._refresh_language_panel()
        self._refresh_alt_source()
        self._notify_language_change()

    def _refresh_language_panel(self) -> None:
        # Update tab button appearances
        for i, tab in enumerate(self._preset_tab_containers):
            is_active = (i == self._active_preset)
            tab.bgcolor = _TOGGLE_ON if is_active else "#33363a"
            txt = tab.content
            txt.color = "#ffffff" if is_active else _TEXT_FAINT
            txt.weight = ft.FontWeight.W_700 if is_active else ft.FontWeight.NORMAL
            try:
                tab.update()
            except Exception:
                pass
        # Update language card labels + tooltips
        src_name = language_name(self._source_lang_code)
        tgt1_name = language_name(self._target_lang_code)
        self._src_lang_card.content.controls[0].value = src_name
        self._src_lang_card.tooltip = self._lang_card_tooltip(self._source_lang_code, kind="self")
        self._tgt1_lang_card.content.controls[0].value = tgt1_name
        self._tgt1_lang_card.tooltip = self._lang_card_tooltip(self._target_lang_code, kind="target")
        self._refresh_translit_col(self._tgt1_translit_col, self._target_lang_code)
        self._rebuild_extra_tgt_rows()
        # Update mini sidebar language indicator
        try:
            src_short = self._source_lang_code.upper()[:2]
            tgt_short = self._target_lang_code.upper()[:2]
            self._mini_lang_text.value = f"{src_short}\n{tgt_short}"
            self._mini_lang_text.update()
        except Exception:
            pass
        for ctrl in (self._src_lang_card, self._tgt1_lang_card, self._tgt1_translit_col):
            try:
                ctrl.update()
            except Exception:
                pass

    # ── Language dialogs ─────────────────────────────────────────────────────

    # ── Translator selector ───────────────────────────────────────────────────

    def set_translator_label(self, label: str, model_value: str = "") -> None:
        self._translator_value_text.value = label
        if model_value:
            self._current_translator_model_value = model_value
        self._current_translator_label = label
        self._refresh_trans_tooltip()
        # Show the active translation model under the TRANS row, like MIC/PEER do.
        self._row_trans.set_sublabel(self._trans_sublabel())
        try:
            if self._translator_value_text.page:
                self._translator_value_text.update()
        except Exception:
            pass

    def _trans_sublabel(self) -> str:
        label = getattr(self, "_current_translator_label", "") or ""
        caption = getattr(self, "_translator_meter_caption", "") or ""
        return f"{label} \u00b7 {caption}" if label and caption else label

    def set_translator_meter(
        self,
        fraction: float | None,
        caption: str = "",
        tone: str = "ok",
        *,
        show_unknown: bool = False,
    ) -> None:
        """Usage ring (percent in its centre) + short caption on the TRANS row.

        fraction: share left (0..1); None hides the ring unless show_unknown,
        which keeps it up reading "--". tone: ok / warning / error colours it.
        """
        color = {"warning": _TOGGLE_WARNING, "error": _TOGGLE_ERROR}.get(tone, _TOGGLE_ON)
        self._translator_meter_caption = caption or ""
        self._row_trans.set_meter(fraction, color, unknown=show_unknown)
        self._row_trans.set_sublabel(self._trans_sublabel())

    def set_translator_account_notice(self, text: str | None) -> None:
        """A translator account problem (no credits, rejected key) shown in the
        notice strip until a translation succeeds again or the user closes it."""
        text = text or None
        if text is None:
            self._translator_account_notice_dismissed = None
        if text == self._translator_account_notice:
            return
        self._translator_account_notice = text
        with contextlib.suppress(Exception):
            self._sync_notice()

    def _visible_account_notice(self) -> str | None:
        notice = getattr(self, "_translator_account_notice", None)
        if notice and notice != getattr(self, "_translator_account_notice_dismissed", None):
            return notice
        return None

    def _on_notice_dismiss_click(self, _event=None) -> None:  # noqa: ANN001
        async def _dismiss() -> None:
            self._translator_account_notice_dismissed = self._translator_account_notice
            self._sync_notice()

        try:
            self.page.run_task(_dismiss)
        except Exception:
            self._translator_account_notice_dismissed = self._translator_account_notice
            with contextlib.suppress(Exception):
                self._sync_notice()

    def show_translation_error(self, error_text: str, *, channel: str | None = None) -> bool:
        """Put the provider's reason under the message that failed to translate.

        Returns True when a pending typed message took the line.
        """
        friendly = friendly_translation_error(error_text)
        col = self._pending_sent_col
        if channel == "peer" or col is None:
            return False
        self._pending_version += 1  # cancel the generic timeout line
        self._pending_sent_col = None
        col.controls.append(
            ft.Text(friendly, color="#e05050", size=11, italic=True, selectable=True)
        )
        pending_text = getattr(self, "_pending_sent_text", None)
        if pending_text is not None:
            pending_text.color = "#888888"
        try:
            if col.page:
                col.update()
        except Exception:
            pass
        return True

    def set_translator_usage(self, usage_text: str | None) -> None:
        """Set the API-usage line shown in the TRANS tooltip (e.g. DeepL characters).

        Pass None to clear it (provider has no usage API, e.g. local Qwen).
        """
        self._translator_usage_text = usage_text or None
        self._refresh_trans_tooltip()

    def _refresh_trans_tooltip(self) -> None:
        label = getattr(self, "_current_translator_label", "") or "—"
        lines = [
            t("dashboard.trans.tooltip"),
            t("dashboard.tooltip.model", model=label),
        ]
        usage = getattr(self, "_translator_usage_text", None)
        if usage:
            lines.append(usage)
        lines.append(t("dashboard.tooltip.right_click_change"))
        self._row_trans.set_tooltip("\n".join(lines))

    def _on_translator_btn_click(self, _=None) -> None:
        if not self.page:
            return
        # Refresh provider usage (e.g. DeepL characters) so the TRANS tooltip is fresh.
        if callable(self.on_request_deepl_usage_refresh):
            try:
                self.on_request_deepl_usage_refresh()
            except Exception:
                pass
        from puripuly_heart.config.settings import TranslationModel

        _ORDERED_MODELS = (
            TranslationModel.GEMMA4,
            TranslationModel.DEEPSEEK_V4_FLASH,
            TranslationModel.DEEPSEEK_V4_PRO,
            TranslationModel.GPT_6_LUNA,
            TranslationModel.GPT_61_SOL,
            TranslationModel.GEMINI_3_FLASH,
            TranslationModel.GEMINI_31_FLASH_LITE,
            TranslationModel.QWEN_35_PLUS,
            TranslationModel.DEEPL,
            TranslationModel.INDEX_TRANSLATE,
            TranslationModel.GOOGLE_TRANSLATE,
            TranslationModel.BING,
            TranslationModel.PAPAGO,
            TranslationModel.LOCAL_LLM,
        )
        _LABELS = {
            TranslationModel.GEMMA4: "Gemma 4 26B",
            TranslationModel.DEEPSEEK_V4_FLASH: "DeepSeek V4 Flash",
            TranslationModel.DEEPSEEK_V4_PRO: "DeepSeek V4 Pro",
            TranslationModel.GPT_6_LUNA: "GPT-6 Luna",
            TranslationModel.GPT_61_SOL: "GPT-6.1 Sol",
            TranslationModel.GEMINI_3_FLASH: "Gemini 3.8 Flash",
            TranslationModel.GEMINI_31_FLASH_LITE: "Gemini 3.5 Flash-Lite",
            TranslationModel.QWEN_35_PLUS: "Qwen 3.5 Plus",
            TranslationModel.DEEPL: "DeepL",
            TranslationModel.INDEX_TRANSLATE: "Index-Translate 35B A3B",
            TranslationModel.GOOGLE_TRANSLATE: "Google Translate",
            TranslationModel.BING: "Bing",
            TranslationModel.PAPAGO: "Papago",
            TranslationModel.LOCAL_LLM: "Local LLMs",
        }
        # Models that require an API key (no managed/free fallback)
        _NEEDS_KEY = {
            TranslationModel.DEEPSEEK_V4_PRO,
            TranslationModel.GPT_6_LUNA,
            TranslationModel.GPT_61_SOL,
            TranslationModel.GEMINI_3_FLASH,
            TranslationModel.GEMINI_31_FLASH_LITE,
            TranslationModel.QWEN_35_PLUS,
            TranslationModel.DEEPL,
        }
        # Dashboard pickers are GATED on a VERIFIED key (api_key_verified) —
        # key entry happens in the cog Settings, whose picker is deliberately
        # unrestricted (selecting a model there reveals its key field). The
        # dashboard is the quick-switch surface: only working options.
        options = []
        for m in _ORDERED_MODELS:
            needs_key = m in _NEEDS_KEY and not self._translator_model_has_key.get(m.value, False)
            desc = t("settings_modal.requires_api_key") if needs_key else ""
            options.append(OptionItem(value=m.value, label=_LABELS.get(m, m.value), description=desc, disabled=needs_key))
        # Usable options first; greyed-out ones sink below (stable sort keeps
        # each group's original order).
        options.sort(key=lambda o: o.disabled)
        # Prefer the live model from settings so the highlight is always accurate,
        # even if the cached label value drifted (e.g. a temporary fallback).
        current_val = ""
        if callable(self.on_request_current_translator):
            try:
                current_val = self.on_request_current_translator() or ""
            except Exception:
                current_val = ""
        if not current_val:
            current_val = getattr(self, "_current_translator_model_value", "") or ""
        SettingsModal(
            self.page,
            t("dashboard.modal.translator"),
            options,
            self._on_translator_selected,
            show_description=True,
        ).open(current_val)

    def _on_translator_selected(self, value: str) -> None:
        if callable(self.on_translator_change):
            self.on_translator_change(value)

    def _on_trans_right_click(self, _=None) -> None:
        self._on_translator_btn_click()

    def set_whisper_availability(self, available: bool, reason_key: str = "") -> None:
        self._whisper_available = bool(available)
        self._whisper_unavailable_reason = reason_key or ""

    def _build_stt_options(self, for_language: str = "") -> list:
        """for_language: the channel's configured language ("" = auto-detect) so
        options that can't handle it are greyed out with a reason."""
        from puripuly_heart.config.settings import STTProviderName
        from puripuly_heart.ui.i18n import provider_label
        # Local models — always free, no API key needed
        _FREE_PROVIDERS = {
            STTProviderName.CUSTOM_STT.value,  # own server: nothing to verify
            STTProviderName.LOCAL_QWEN.value,
            STTProviderName.LOCAL_PARAKEET_V3.value,
            STTProviderName.LOCAL_PARAKEET_JAPANESE.value,
            STTProviderName.WHISPER.value,
        }
        options = []
        for p in STTProviderName:
            if p.value in _FREE_PROVIDERS:
                needs_key = False
            else:
                needs_key = not self._stt_provider_has_key.get(p.value, False)
            disabled = needs_key
            desc = t("settings_modal.requires_api_key") if needs_key else ""
            # Whisper's model downloads from HuggingFace; only when that's unreachable (and
            # the model isn't cached) do we grey it out with a clear reason. When it's fine,
            # no description — don't nag about a download the user may already have.
            if p == STTProviderName.WHISPER and not self._whisper_available:
                disabled = True
                desc = t(self._whisper_unavailable_reason or "dashboard.whisper_hub_unreachable")
            # The local Qwen model can't hear every language. When this channel's
            # language is outside its set, selecting it would silently transcribe
            # nothing — grey it out with the reason instead of allowing a dead pick.
            _local_lang_ok = None
            if p == STTProviderName.LOCAL_QWEN:
                _local_lang_ok = is_local_qwen_supported
            elif p == STTProviderName.LOCAL_PARAKEET_V3:
                from puripuly_heart.core.language import is_local_parakeet_v3_supported

                _local_lang_ok = is_local_parakeet_v3_supported
            elif p == STTProviderName.LOCAL_PARAKEET_JAPANESE:
                from puripuly_heart.core.language import is_local_parakeet_ja_supported

                _local_lang_ok = is_local_parakeet_ja_supported
            if (
                _local_lang_ok is not None
                and for_language
                and not _local_lang_ok(for_language)
            ):
                disabled = True
                desc = t(
                    "stt.option.local_qwen_unsupported_language",
                    language=language_name(for_language),
                )
            options.append(OptionItem(value=p.value, label=provider_label(p.value), description=desc, disabled=disabled))
        # Usable options first; greyed-out ones sink below (stable sort keeps
        # each group's original order).
        options.sort(key=lambda o: o.disabled)
        return options

    def set_stt_key_flags(self, flags: dict) -> None:
        """Update which STT providers have their API key set. flags: {provider_value: bool}"""
        self._stt_provider_has_key.update(flags)

    def set_translator_key_flags(self, flags: dict) -> None:
        """Update which translation models have their API key set. flags: {model_value: bool}"""
        self._translator_model_has_key.update(flags)

    def _on_stt_right_click(self, _=None) -> None:
        if not self.page:
            return
        from puripuly_heart.config.settings import STTProviderName
        current = getattr(self, "_current_stt_provider_value", STTProviderName.LOCAL_QWEN.value)
        SettingsModal(self.page, t("dashboard.modal.mic_stt"), self._build_stt_options(for_language=self._source_lang_code), self._on_stt_provider_selected, show_description=True).open(current)

    def _on_stt_provider_selected(self, value: str) -> None:
        if callable(self.on_stt_provider_change):
            self.on_stt_provider_change(value)

    def _on_peer_right_click(self, _=None) -> None:
        if not self.page:
            return
        from puripuly_heart.config.settings import STTProviderName
        current = getattr(self, "_current_peer_stt_provider_value", STTProviderName.LOCAL_QWEN.value)
        SettingsModal(self.page, t("dashboard.modal.peer_stt"), self._build_stt_options(for_language=self._peer_source_lang_code), self._on_peer_stt_provider_selected, show_description=True).open(current)

    def _on_peer_stt_provider_selected(self, value: str) -> None:
        if callable(self.on_peer_stt_provider_change):
            self.on_peer_stt_provider_change(value)

    def set_stt_provider_label(self, label: str, provider_value: str = "") -> None:
        if provider_value:
            self._current_stt_provider_value = provider_value
        self._refresh_stt_tooltip(label)
        self._refresh_recognition_sublabel("self")

    def set_recognition_status(self, channel: str, status: str) -> None:
        """status: "preparing" while speech recognition starts, "unavailable"
        when it failed, "" once it runs (or is off) - the row then shows the
        model name again."""
        if channel not in ("self", "peer"):
            return
        statuses = getattr(self, "_recognition_status", None)
        if statuses is None:
            statuses = {}
            self._recognition_status = statuses
        if statuses.get(channel, "") == status:
            return
        statuses[channel] = status
        self._refresh_recognition_sublabel(channel)

    def _refresh_recognition_sublabel(self, channel: str) -> None:
        status = (getattr(self, "_recognition_status", None) or {}).get(channel, "")
        if channel == "self":
            row, label = self._row_stt, getattr(self, "_current_stt_label", "")
        else:
            row, label = self._row_peer, getattr(self, "_current_peer_stt_label", "")
        if status == "preparing":
            row.set_sublabel(t("dashboard.recognition.preparing"))
        elif status == "unavailable":
            row.set_sublabel(t("dashboard.recognition.unavailable"), color=_TOGGLE_WARNING)
        else:
            row.set_sublabel(label)

    def set_stt_input_device(self, device_name: str) -> None:
        self._stt_input_device = device_name or ""
        self._refresh_stt_tooltip()

    def _refresh_stt_tooltip(self, label: str | None = None) -> None:
        if label is None:
            label = getattr(self, "_current_stt_label", "")
        else:
            self._current_stt_label = label
        tip = t("dashboard.mic.tooltip") + "\n" + t("dashboard.tooltip.model", model=label)
        if self._stt_input_device:
            tip += "\n" + t("dashboard.tooltip.device", device=self._stt_input_device)
        tip += "\n" + t("dashboard.tooltip.right_click_change")
        self._row_stt.set_tooltip(tip)

    def set_peer_source_display(self, label: str, kind: str,
                                available: bool = True,
                                icon_src: str | None = None) -> None:
        """r606: the PEER card's source pill. kind: vrchat|discord|generic|device."""
        if icon_src:
            # r609: the app's real exe icon, like the Steam module's game art
            self._peer_source_icon_slot.content = ft.Image(
                src=icon_src, width=18, height=18,
                fit=ft.ImageFit.CONTAIN, border_radius=3)
        else:
            icon = {"vrchat": ft.Icons.SPORTS_ESPORTS,
                    "discord": ft.Icons.HEADSET_MIC,
                    "generic": ft.Icons.APPS}.get(kind, ft.Icons.SPEAKER_OUTLINED)
            self._peer_source_icon_slot.content = ft.Icon(
                icon, size=14, color=_TEXT_MUTED)
        # r621: no textual "(not running)" marker — the warning color plus
        # the row tooltip carry the offline state without eating pill width
        self._peer_source_label.value = label
        self._peer_source_label.color = (_TEXT_MUTED if available
                                         else _TOGGLE_WARNING)
        self._peer_source_row.tooltip = (
            None if available
            else t("capture.app_not_running",
                   default="App not running right now"))
        with contextlib.suppress(Exception):
            if self._peer_source_row.page:
                self._peer_source_row.update()

    def set_peer_stt_provider_label(self, label: str, provider_value: str = "") -> None:
        if provider_value:
            self._current_peer_stt_provider_value = provider_value
        self._refresh_peer_tooltip(label)
        self._refresh_recognition_sublabel("peer")

    def _refresh_peer_tooltip(self, label: str | None = None) -> None:
        if label is None:
            label = getattr(self, "_current_peer_stt_label", "")
        else:
            self._current_peer_stt_label = label
        self._row_peer.set_tooltip(
            t("dashboard.peer.tooltip")
            + "\n" + t("dashboard.tooltip.model", model=label)
            + "\n" + t("dashboard.tooltip.right_click_change")
        )

    def _translation_pair_counterpart(self, *, picking_source: bool) -> set[str]:
        """The language(s) to grey out so X -> X pairs can't be built (per tab).

        Unified layout: typed messages target the partner's language, so the
        pair is source <-> peer_source. Separate layout: source <-> target.
        """
        if picking_source:
            if self._unified_translation:
                # Unified: the counterpart field is the PEER VOICE language —
                # a speech-recognition hint, not a translation target. English
                # user + English partner is a legitimate setup (transcription
                # without translation), so nothing is disabled here.
                return set()
            other = self._target_lang_code
        else:
            other = self._source_lang_code
        return {other} if other else set()

    def _open_source_dialog(self, _=None):
        auto_label = t("language.auto", default="Auto Detect")
        source_langs = [("", auto_label)] + list(self._LANG_OPTIONS)
        modal = LanguageModal(
            page=self.page, languages=source_langs, on_select=self._on_source_select,
            disabled_codes=self._translation_pair_counterpart(picking_source=True),
        )
        modal.open(current=self._source_lang_code, recent=self._recent_source_langs)

    def _open_target_dialog(self, _=None):
        modal = LanguageModal(
            page=self.page,
            languages=self._LANG_OPTIONS,
            on_select=self._on_target_select,
            disabled_codes=self._translation_pair_counterpart(picking_source=False),
        )
        modal.open(current=self._target_lang_code, recent=self._recent_target_langs)

    def _open_extra_target_dialog(self, idx: int = 0, _e=None):
        if idx >= len(self._extra_target_lang_codes):
            return
        modal = LanguageModal(
            page=self.page,
            languages=self._LANG_OPTIONS,
            on_select=lambda code, i=idx: self._on_extra_target_select(i, code),
            disabled_codes=self._translation_pair_counterpart(picking_source=False),
        )
        modal.open(current=self._extra_target_lang_codes[idx], recent=self._recent_target_langs)

    # ── Inline transliteration chips ─────────────────────────────────────────

    _PINYIN_LANGS = {"zh", "cmn"}
    _ROMAJI_LANGS = {"ja", "jpn"}
    _ROMAJA_LANGS = {"ko", "kor"}
    _LATIN_LANGS = {"ru", "uk", "bg", "el", "ar", "hi", "th"}

    def _translit_script(self, lang_code: str) -> str | None:
        # Auto Detect (empty) → a generic "Latin" toggle that flips pinyin+romaji+latin
        # together, so whatever language the recognizer detects gets romanized.
        if not lang_code or not lang_code.strip():
            return "auto"
        base = lang_code.lower().split("-")[0]
        if base in self._PINYIN_LANGS:
            return "pinyin"
        if base in self._ROMAJI_LANGS:
            return "romaji"
        if base in self._ROMAJA_LANGS:
            return "romaja"
        if base in self._LATIN_LANGS:
            return "latin"
        return None

    # fmt id -> (include_source, send_reading, reading_only)
    _CHATBOX_FMT_FLAGS = {
        "orig_trans":      (True,  False, False),
        "orig_read_trans": (True,  True,  False),
        "read_trans":      (False, True,  False),
        "read_only":       (False, True,  True),
        "trans_only":      (False, False, False),
    }

    def _build_lang_swap_btn(self) -> ft.Control:
        """Header button that swaps Your language <-> Target language."""
        icon = ft.Container(
            content=ft.Icon(ft.Icons.SWAP_VERT, size=15, color=_TEXT_MUTED),
            padding=ft.padding.all(3), border_radius=4,
            tooltip=t("dashboard.tooltip.swap_languages"),
            on_click=self._on_swap_languages,
            on_hover=lambda e: (
                setattr(e.control, "bgcolor", "#33343a" if e.data == "true" else ft.Colors.TRANSPARENT)
                or (e.control.update() if e.control.page else None)
            ),
        )
        return icon

    def _on_swap_languages(self, _e=None) -> None:
        logger.info("[LangNotify] SWAP BUTTON clicked (event=%r)", _e)
        src, tgt = self._source_lang_code, self._peer_source_lang_code
        if self._auto_detect_voice or not src or not tgt:
            # Auto Detect (flag or legacy-empty) can't move into the concrete
            # slots — swapping while it's active exchanged the HIDDEN pinned
            # values and migrated extra rows across sections. No-op instead.
            return
        self._source_lang_code, self._peer_source_lang_code = tgt, src
        # Extras swap too: the second "Your language" (alt) and the extra
        # Target language are both single optional slots, so they trade
        # places — swapping twice restores the original setup. An Auto
        # Detect ("") extra peer slot can't become an alt source; drop it.
        old_alt = self._alt_source_lang_code
        old_extras = list(self._extra_peer_source_lang_codes)
        new_alt = old_extras[0] if old_extras and old_extras[0] else None
        self._alt_source_lang_code = new_alt
        self._extra_peer_source_lang_codes = [old_alt] if old_alt else []
        # Re-assert the typed-target mirror against the new Target language.
        self._apply_unified_target_sync()
        self._update_input_font()
        self._refresh_language_panel()
        self._refresh_language_rows()
        self._refresh_alt_source()
        self._rebuild_extra_peer_src_rows()
        self._notify_language_change()

    def _build_translit_gear(self) -> ft.Control:
        """A single cog on the TEXT TRANSLATION header that opens the format menu."""
        icon = ft.Container(
            content=ft.Icon(ft.Icons.TUNE, size=14, color=_TEXT_MUTED),
            padding=ft.padding.all(3), border_radius=4,
            tooltip=t("dashboard.translit.options.tooltip"),
            on_hover=lambda e: (
                setattr(e.control, "bgcolor", "#33343a" if e.data == "true" else ft.Colors.TRANSPARENT)
                or (e.control.update() if e.control.page else None)
            ),
        )
        self._translit_gear = ft.GestureDetector(content=icon, on_tap_down=self._open_translit_menu)
        return self._translit_gear

    def _build_translit_col(self, lang_code: str) -> ft.Column:
        # Per-row transliteration chips were replaced by a single cog on the TEXT
        # TRANSLATION header. Keep an invisible placeholder so the row-building code that
        # references these columns keeps working without per-language controls.
        return ft.Column([], visible=False, height=0, spacing=0, data={"script": None})

    def _active_reading_script(self) -> str | None:
        """The script (pinyin/romaji/romaja/latin) of the first romanizable language in
        play — target, extra targets, or peer — so the cog menu shows the right reading
        word. Returns None when nothing in play is romanizable."""
        codes = [self._target_lang_code] + list(self._extra_target_lang_codes)
        with contextlib.suppress(Exception):
            codes.append(self._effective_peer_source_lang_code())
            codes.append(self._effective_peer_target_lang_code())
        for code in codes:
            sc = self._translit_script(code)
            if sc in ("pinyin", "romaji", "romaja", "latin"):
                return sc
        with contextlib.suppress(Exception):
            if self._auto_translit_should_show():
                return "auto"
        return None

    def _reading_word(self, script: str | None) -> str:
        return {
            "pinyin": t("dashboard.translit.pinyin"),
            "romaji": t("dashboard.translit.romaji"),
            "romaja": t("dashboard.translit.romaja"),
        }.get(script or "", t("dashboard.translit.romanization"))

    def _current_chatbox_fmt(self) -> str:
        if self._chatbox_reading_only:
            return "read_only"
        send_reading = self.send_pinyin or self.send_romaji or self.send_latin
        if self._chatbox_include_source and send_reading:
            return "orig_read_trans"
        if self._chatbox_include_source:
            return "orig_trans"
        if send_reading:
            return "read_trans"
        return "trans_only"

    def _pick_chatbox_fmt(self, fmt: str) -> None:
        inc, read, ronly = self._CHATBOX_FMT_FLAGS.get(fmt, (True, False, False))
        self._chatbox_include_source = inc
        self.send_pinyin = self.send_romaji = self.send_latin = read
        self._chatbox_reading_only = ronly
        if callable(self.on_chatbox_format_change):
            self.on_chatbox_format_change(fmt)

    def _pick_chat_log_fmt(self, fmt: str) -> None:
        self._chat_log_format = fmt
        if callable(self.on_chat_log_format_change):
            self.on_chat_log_format_change(fmt)
        # r550 (user expectation): the format applies to what's already on
        # screen — OCR entries rebuild themselves in place right away
        with contextlib.suppress(Exception):
            self._reformat_ocr_entries()

    def _reformat_ocr_entries(self) -> None:
        reg = list(getattr(self, "_ocr_repaint_reg", None) or [])
        if not reg or self._chat_list_view is None:
            return
        self._ocr_repaint_reg = []
        for ref, kwargs in reg:
            entry = ref()
            if entry is None:
                continue
            with contextlib.suppress(ValueError, Exception):
                idx = self._chat_list_view.controls.index(entry)
                self._chat_list_view.controls.remove(entry)
                self.append_chat_entry(insert_at=idx, **kwargs)
        with contextlib.suppress(Exception):
            if self._chat_list_view.page:
                self._chat_list_view.update()

    def _toggle_overlay_reading(self) -> None:
        new = not (self.show_pinyin or self.show_romaji or self.show_latin)
        self.show_pinyin = self.show_romaji = self.show_latin = new
        self._emit_transliteration_change()

    def _open_chat_gear_menu(self) -> None:
        try:
            page_w = float(getattr(self.page, "width", None) or 1200)
        except Exception:
            page_w = 1200.0

        class _Anchor:
            pass

        anchor = _Anchor()
        anchor.global_x = max(40.0, page_w - 320.0)
        anchor.global_y = 46.0
        self._open_translit_menu(anchor, include_chat_actions=True)

    def _on_chat_power(self) -> None:
        if self.page:
            self.page.run_task(self._chat_power_async)

    async def _chat_power_async(self) -> None:
        """One click turns MIC / PEER / TRANS all off (remembering which were
        on); the next click restores exactly those. The three flows are
        SERIALIZED with small gaps — fired back-to-back they raced and left
        the TRANS row waiting forever."""
        turning_off = not getattr(self, "_chat_module_off", False)
        peer_on = False
        if self._overlay_peer_contract is not None:
            peer_on = bool(self._overlay_peer_contract.peer.intent_enabled)
        cur = (bool(self.is_stt_on), peer_on, bool(self.is_translation_on))
        if turning_off:
            self._chat_power_prev = cur
            want = (False, False, False)
            order = ((0, self._toggle_stt), (1, self._toggle_peer_translation),
                     (2, self._toggle_translation))
        else:
            want = getattr(self, "_chat_power_prev", (False, False, True))
            # TRANS first on restore — the voice channels feed through it
            order = ((2, self._toggle_translation), (0, self._toggle_stt),
                     (1, self._toggle_peer_translation))
        for idx, fn in order:
            if bool(cur[idx]) != bool(want[idx]):
                with contextlib.suppress(Exception):
                    fn()
                await asyncio.sleep(0.35)
        self._chat_module_off = turning_off
        with contextlib.suppress(Exception):
            _sl = getattr(self._row_trans, "set_loading", None)
            if callable(_sl):
                _sl(False)
            self._sync_translation_button_state()
        with contextlib.suppress(Exception):
            self._tab_vrc.opacity = 0.45 if turning_off else 1.0
            self._tab_vrc.update()

    def _open_translit_menu(self, e, include_chat_actions: bool = False) -> None:
        """Rich popover matching the overlay right-click menu: a section header, a Chatbox
        'format' button that expands to a radio list (like Display/Size), and On/Off pills
        for the overlay reading + grouped pinyin."""
        x, y = self._tap_xy(e)
        script = self._active_reading_script()
        rw = self._reading_word(script)

        # ── shared styling helpers (mirror _on_overlay_right_click) ──────────────
        def _section_row(label: str, control: Any, top: int = 4,
                         tooltip: str | None = None) -> ft.Container:
            _row: list[Any] = [ft.Text(label, size=11, color=_TEXT_MUTED)]
            if tooltip:
                _row.append(ft.Container(
                    content=ft.Icon(ft.Icons.INFO_OUTLINE, size=11, color=_TEXT_FAINT),
                    tooltip=tooltip,
                    padding=ft.padding.only(left=3),
                ))
            _row.append(ft.Container(expand=True))
            _row.append(control)
            return ft.Container(
                content=ft.Row(
                    _row, spacing=0,
                    vertical_alignment=ft.CrossAxisAlignment.CENTER,
                ),
                padding=ft.padding.only(left=10, right=10, top=top, bottom=2),
            )


        def _row_tt(key: str, control, top: int = 4) -> ft.Container:
            # Labeled row with an auto info tooltip from '<key>.tooltip'.
            return _section_row(t(key), control, top=top,
                                tooltip=t(key + ".tooltip"))

        def _bool_pill(state_ref: list[bool], on_change) -> ft.Container:
            lbl = ft.Text(
                t("settings.option.on") if state_ref[0] else t("settings.option.off"),
                size=11, color=_TOGGLE_ON if state_ref[0] else _TEXT_FAINT,
                weight=ft.FontWeight.W_600,
            )
            box = ft.Container(
                content=lbl, padding=ft.padding.symmetric(horizontal=8, vertical=4),
                border_radius=6, border=ft.border.all(1, _TOGGLE_ON if state_ref[0] else "#3a3b3f"),
            )
            def _click(_ev, _r=state_ref, _l=lbl, _b=box):
                _r[0] = not _r[0]
                _l.value = t("settings.option.on") if _r[0] else t("settings.option.off")
                _l.color = _TOGGLE_ON if _r[0] else _TEXT_FAINT
                _b.border = ft.border.all(1, _TOGGLE_ON if _r[0] else "#3a3b3f")
                try: _l.update(); _b.update()
                except Exception: pass
                on_change(_r[0])
            box.on_click = _click
            return box

        def _div() -> ft.Container:
            return ft.Container(height=1, bgcolor="#3a3b3f",
                                margin=ft.margin.symmetric(vertical=3, horizontal=6))

        # ── chatbox format: summary button that expands to a radio list ──────────
        fmt_ids = ["orig_trans"]
        if script is not None:
            fmt_ids += ["orig_read_trans", "read_trans", "read_only"]
        fmt_ids.append("trans_only")

        def _fmt_label(fid: str) -> str:
            return t(f"dashboard.translit.fmt.{fid}", system=rw)

        def _mk_fmt_selector(current_id: str, on_pick,
                             label_key: str) -> ft.Column:
            # Summary button expanding to a radio list; used twice — once for
            # the CHATBOX (what VRChat receives) and once for the CHAT LOG
            # (what the in-app log shows). Independent selections.
            cur = [current_id]
            _btn_text = ft.Text(
                _fmt_label(cur[0]), size=11, color=_TOGGLE_ON, weight=ft.FontWeight.W_600,
                no_wrap=True, overflow=ft.TextOverflow.ELLIPSIS,
            )
            _btn = ft.Container(
                content=_btn_text, padding=ft.padding.symmetric(horizontal=8, vertical=4),
                border_radius=6, bgcolor="#1a2e2a", border=ft.border.all(1, _TOGGLE_ON),
            )
            _icons: dict[str, Any] = {}
            _rows: list[Any] = []
            for fid in fmt_ids:
                _active = fid == cur[0]
                _ic = ft.Icon(
                    ft.Icons.RADIO_BUTTON_CHECKED if _active else ft.Icons.RADIO_BUTTON_UNCHECKED,
                    size=15, color=_TOGGLE_ON if _active else _TEXT_FAINT,
                )
                _icons[fid] = _ic
                _row_lbl = ft.Text(_fmt_label(fid), size=12, color=_TEXT_PRIMARY, expand=True)
                def _on_row(_ev, _f=fid):
                    if cur[0] == _f:
                        return
                    cur[0] = _f
                    on_pick(_f)
                    for _k, _i in _icons.items():
                        _sel = _k == _f
                        _i.name = ft.Icons.RADIO_BUTTON_CHECKED if _sel else ft.Icons.RADIO_BUTTON_UNCHECKED
                        _i.color = _TOGGLE_ON if _sel else _TEXT_FAINT
                    _btn_text.value = _fmt_label(_f)
                    try:
                        _btn_text.update()
                        for _i in _icons.values():
                            _i.update()
                    except Exception: pass
                _rows.append(ft.Container(
                    content=ft.Row([_ic, _row_lbl], spacing=8,
                                   vertical_alignment=ft.CrossAxisAlignment.CENTER),
                    padding=ft.padding.only(left=18, right=10, top=6, bottom=6),
                    border_radius=5, on_click=_on_row,
                    on_hover=lambda e2: (
                        setattr(e2.control, "bgcolor", "#2a3040" if e2.data == "true" else ft.Colors.TRANSPARENT)
                        or (e2.control.update() if e2.control.page else None)
                    ),
                ))
            _rows_col = ft.Column(_rows, spacing=0, tight=True, visible=False)
            _expanded = [False]
            def _toggle(_ev):
                _expanded[0] = not _expanded[0]
                _rows_col.visible = _expanded[0]
                try: _rows_col.update()
                except Exception: pass
            _btn.on_click = _toggle
            return ft.Column(
                [_section_row(t(label_key), _btn,
                              tooltip=t(label_key + ".tooltip")),
                 _rows_col],
                spacing=0, tight=True,
            )

        _fmt_section = _mk_fmt_selector(
            self._current_chatbox_fmt(), self._pick_chatbox_fmt,
            "dashboard.translit.menu.chatbox_short")
        _log_fmt_cur = str(self._chat_log_format)
        if _log_fmt_cur not in fmt_ids:
            _log_fmt_cur = "trans_only" if _log_fmt_cur not in (
                "orig_trans", "orig_read_trans", "read_trans", "read_only",
                "trans_only") else _log_fmt_cur
        _READING_LOG_FMTS = ("orig_read_trans", "read_trans", "read_only")
        _chat_reading_col_ref: list[Any] = [None]

        def _pick_log_fmt_sync(fmt: str) -> None:
            self._pick_chat_log_fmt(fmt)
            _col = _chat_reading_col_ref[0]
            if _col is not None:
                _col.visible = fmt in _READING_LOG_FMTS
                try:
                    _col.update()
                except Exception:
                    pass

        _log_fmt_section = _mk_fmt_selector(
            _log_fmt_cur if _log_fmt_cur in fmt_ids else "orig_trans",
            _pick_log_fmt_sync,
            "dashboard.translit.menu.log_short")

        # ── per-language chat reading checkboxes (indented under the log format).
        _chat_reading_spec = [
            ("dashboard.overlay.reading.pinyin", "_chat_show_pinyin", "chat_show_pinyin"),
            ("dashboard.overlay.reading.romaji", "_chat_show_romaji", "chat_show_romaji"),
            ("dashboard.overlay.reading.romaja", "_chat_show_romaja", "chat_show_romaja"),
            ("dashboard.overlay.reading.latin",  "_chat_show_latin",  "chat_show_latin"),
        ]
        _chat_reading_rows: list[Any] = []
        for key, attr, field_name in _chat_reading_spec:
            state = [getattr(self, attr)]
            _lbl = ft.Text(t(key), size=11, color=_TEXT_PRIMARY, expand=True)
            _chk_icon = ft.Icon(
                ft.Icons.CHECK_BOX if state[0] else ft.Icons.CHECK_BOX_OUTLINE_BLANK,
                size=14, color=_TOGGLE_ON if state[0] else _TEXT_FAINT,
            )
            def _on_chat_reading_row(_ev, _attr=attr, _fn=field_name, _s=state, _ic=_chk_icon):
                _s[0] = not _s[0]
                setattr(self, _attr, _s[0])
                _ic.name = ft.Icons.CHECK_BOX if _s[0] else ft.Icons.CHECK_BOX_OUTLINE_BLANK
                _ic.color = _TOGGLE_ON if _s[0] else _TEXT_FAINT
                try:
                    _ic.update()
                except Exception: pass
                if callable(self.on_chat_reading_flag_change):
                    self.on_chat_reading_flag_change(_fn, _s[0])
                with contextlib.suppress(Exception):
                    self._reformat_ocr_entries()
            _chat_reading_rows.append(ft.Container(
                content=ft.Row([_chk_icon, _lbl], spacing=8,
                               vertical_alignment=ft.CrossAxisAlignment.CENTER),
                padding=ft.padding.only(left=26, right=10, top=4, bottom=4),
                border_radius=5,
                on_click=_on_chat_reading_row,
                on_hover=lambda e: (
                    setattr(e.control, "bgcolor", "#2a3040" if e.data == "true" else ft.Colors.TRANSPARENT)
                    or (e.control.update() if e.control.page else None)
                ),
            ))
        # Only meaningful when the chosen log format has a reading line — hide
        # otherwise ("Original + Translation" showed ticked pinyin boxes that
        # did nothing, which read as "pinyin is on").
        _chat_reading_col = ft.Column(
            _chat_reading_rows, spacing=0, tight=True,
            visible=_log_fmt_cur in _READING_LOG_FMTS,
        )
        _chat_reading_col_ref[0] = _chat_reading_col
        _log_fmt_section = ft.Column(
            [_log_fmt_section, _chat_reading_col], spacing=0, tight=True,
        )

        # ── overlay reading + grouped pinyin (On/Off pills), reading langs only ──
        extra_rows: list[Any] = []
        if script is not None:
            _sr_ref = [self.show_pinyin or self.show_romaji or self.show_latin]
            def _on_show(val: bool):
                self.show_pinyin = self.show_romaji = self.show_latin = val
                self._emit_transliteration_change()
                with contextlib.suppress(Exception):
                    self._reformat_ocr_entries()
            extra_rows.append(_section_row(
                t("dashboard.translit.menu.show_reading", system=rw), _bool_pill(_sr_ref, _on_show),
                tooltip=t("dashboard.translit.menu.show_reading.tooltip", system=rw)))
            # Grouped vs per-syllable(pinyin)/per-mora(romaji). Romaji is grouped by default;
            # turning this off gives the per-character reading.
            if script in ("pinyin", "romaji"):
                _gp_ref = [self._pinyin_word_grouping]
                extra_rows.append(_section_row(
                    t("dashboard.translit.words", system=rw),
                    _bool_pill(_gp_ref, self._on_pinyin_grouping_toggle),
                    tooltip=t("dashboard.translit.words.tooltip", system=rw)))

        # ── auto detect voice: peer voice language auto-detection, decoupled
        # from the concrete "Target language" pick (which typed messages use).
        _adv_ref = [bool(self._auto_detect_voice)]

        def _on_adv(val: bool):
            self._auto_detect_voice = bool(val)
            self._sync_auto_detect_badge()
            self._refresh_language_rows()
            self._rebuild_extra_peer_src_rows()
            _adio_row.visible = bool(val)
            try:
                _adio_row.update()
            except Exception:
                pass
            if callable(self.on_auto_detect_voice_change):
                self.on_auto_detect_voice_change(bool(val))

        _adv_row = _section_row(
            t("dashboard.menu.auto_detect_voice"), _bool_pill(_adv_ref, _on_adv),
            tooltip=t("dashboard.menu.auto_detect_voice.tooltip"))

        # Indented refinement: with auto-detect on, drop speech detected as the
        # user's own language (their voice echoing back through the call).
        # Checkbox-row format (like the reading toggles); hidden entirely
        # while auto-detect is off — it only applies in that mode.
        _adio_state = [bool(self._auto_detect_ignore_own)]
        _adio_icon = ft.Icon(
            ft.Icons.CHECK_BOX if _adio_state[0] else ft.Icons.CHECK_BOX_OUTLINE_BLANK,
            size=14, color=_TOGGLE_ON if _adio_state[0] else _TEXT_FAINT,
        )
        _adio_lbl = ft.Text(
            t("dashboard.menu.auto_detect_ignore_own"),
            size=11, color=_TEXT_PRIMARY, expand=True,
        )

        def _on_adio_row(_ev):
            _adio_state[0] = not _adio_state[0]
            self._auto_detect_ignore_own = _adio_state[0]
            _adio_icon.name = (
                ft.Icons.CHECK_BOX if _adio_state[0] else ft.Icons.CHECK_BOX_OUTLINE_BLANK
            )
            _adio_icon.color = _TOGGLE_ON if _adio_state[0] else _TEXT_FAINT
            try:
                _adio_icon.update()
            except Exception:
                pass
            if callable(self.on_auto_detect_ignore_own_change):
                self.on_auto_detect_ignore_own_change(_adio_state[0])

        _adio_row = ft.Container(
            content=ft.Row([_adio_icon, _adio_lbl], spacing=8,
                           vertical_alignment=ft.CrossAxisAlignment.CENTER),
            padding=ft.padding.only(left=26, right=10, top=4, bottom=4),
            border_radius=5,
            on_click=_on_adio_row,
            tooltip=t("dashboard.menu.auto_detect_ignore_own.tooltip"),
            visible=bool(self._auto_detect_voice),
            on_hover=lambda e: (
                setattr(e.control, "bgcolor", "#2a3040" if e.data == "true" else ft.Colors.TRANSPARENT)
                or (e.control.update() if e.control.page else None)
            ),
        )
        # "Ignore filler sounds" — skip grunt-only voice lines ("hmm")
        # before they cost translator tokens; typed chat is never filtered.
        _igf_ref = [bool(self._ignore_fillers)]

        def _on_igf(v: bool) -> None:
            self._ignore_fillers = bool(v)
            if callable(self.on_ignore_fillers_change):
                self.on_ignore_fillers_change(bool(v))

        _igf_row = _row_tt("dashboard.menu.ignore_fillers",
                           _bool_pill(_igf_ref, _on_igf))

        _adv_row = ft.Column([_adv_row, _adio_row, _igf_row],
                             spacing=0, tight=True)

        # ── separate text translation: mirrors the Settings row, applies live.
        _sep_ref = [not bool(self._unified_translation)]

        def _on_sep(val: bool):
            if callable(self.on_separate_text_translation_change):
                self.on_separate_text_translation_change(bool(val))

        _sep_row = _section_row(
            t("settings.separate_text_translation"), _bool_pill(_sep_ref, _on_sep),
            tooltip=t("settings.separate_text_translation.tooltip"))

        # ── assemble ─────────────────────────────────────────────────────────────
        children: list[Any] = [
            ft.Container(
                content=ft.Row([
                    ft.Icon(ft.Icons.TUNE, size=13, color=_TEXT_MUTED),
                    ft.Text(t("dashboard.translit.menu.title"), size=12,
                            color=_TEXT_MUTED, weight=ft.FontWeight.W_600),
                ], spacing=6, tight=True),
                padding=ft.padding.only(left=10, right=10, top=8, bottom=2),
            ),
            _fmt_section,
            _log_fmt_section,
        ]
        if include_chat_actions:
            def _opt_dots(opener):
                def _open(ev):
                    with contextlib.suppress(Exception):
                        self._translit_popover_close()
                    with contextlib.suppress(Exception):
                        opener(ev)
                return ft.GestureDetector(
                    content=ft.Container(
                        content=ft.Icon(ft.Icons.MORE_HORIZ, size=15,
                                        color=_TEXT_MUTED),
                        padding=ft.padding.symmetric(horizontal=4, vertical=2),
                        border_radius=4,
                    ),
                    on_tap_down=_open,
                )

            def _chat_toggle(label, is_on, toggle, opener=None):
                pill = _bool_pill([bool(is_on)],
                                  lambda _v, _t=toggle: _t(None))
                controls = [pill]
                if opener is not None:
                    controls.insert(0, _opt_dots(opener))
                return _section_row(label, ft.Row(
                    controls, spacing=6, tight=True,
                    vertical_alignment=ft.CrossAxisAlignment.CENTER))

            _toggle_rows: list[Any] = []
            if getattr(self._vrc_mute_sync_btn, "visible", True):
                _toggle_rows.append(_chat_toggle(
                    t("dashboard.button.mute_sync"),
                    self._vrc_mute_sync, self._on_vrc_mute_sync_click))
            _toggle_rows.append(_chat_toggle(
                t("dashboard.button.loopback"),
                self._chatbox_send_peer, self._on_chatbox_peer_btn_click,
                self._on_loopback_right_click))
            _toggle_rows.append(_chat_toggle(
                "OCR", self._ocr_on, self._on_ocr_btn_click,
                self._on_ocr_right_click))
            _toggle_rows.append(_div())
            children[1:1] = _toggle_rows
        if extra_rows:
            children.append(_div())
            children += extra_rows
        children.append(_div())
        children.append(_adv_row)
        children.append(_sep_row)
        if include_chat_actions:
            def _action_row(icon, label, cb):
                def _click(_ev):
                    with contextlib.suppress(Exception):
                        self._translit_popover_close()
                    with contextlib.suppress(Exception):
                        cb()
                return ft.Container(
                    content=ft.Row([
                        ft.Icon(icon, size=14, color=_TEXT_MUTED),
                        ft.Text(label, size=12, color=_TEXT_PRIMARY),
                    ], spacing=8, vertical_alignment=ft.CrossAxisAlignment.CENTER),
                    padding=ft.padding.symmetric(horizontal=10, vertical=6),
                    border_radius=4, ink=True, on_click=_click,
                )
            children.append(_div())
            if callable(self.on_toggle_floating_chat):
                _open = False
                with contextlib.suppress(Exception):
                    _open = bool(self.floating_chat_open()) if callable(
                        self.floating_chat_open) else False
                children.append(_action_row(
                    ft.Icons.PICTURE_IN_PICTURE_ALT,
                    t("dashboard.menu.floating_chat_close" if _open
                      else "dashboard.menu.floating_chat"),
                    lambda: self.on_toggle_floating_chat(),
                ))
            children.append(_action_row(
                ft.Icons.DELETE_SWEEP_OUTLINED,
                t("dashboard.menu.clear_chat", default="Clear chat"),
                lambda: self._on_chat_clear(None),
            ))
            children.append(_action_row(
                ft.Icons.SETTINGS_OUTLINED,
                t("dashboard.menu.settings", default="Settings"),
                lambda: (self.on_open_settings_page()
                         if callable(self.on_open_settings_page) else None),
            ))
        children.append(ft.Container(height=4))
        content = ft.Container(content=ft.Column(
            children, spacing=0, tight=True, horizontal_alignment=ft.CrossAxisAlignment.STRETCH))
        # r653: the height estimate drives whether the popover caps to the window
        # and scrolls. r650's `len(children) * 46` grossly over-counted a menu
        # that is mostly thin dividers and short rows, so on a tall window the
        # panel got pinned to the whole window height and grew as it was resized,
        # leaving a big empty area below the last row. Estimate accurately by
        # summing realistic per-row heights (dividers ~7, spacer ~4, rows ~32),
        # recursing into the format sub-columns so only their VISIBLE rows count.
        def _est_child_h(c: Any) -> float:
            h = getattr(c, "height", None)
            if h == 1:   # _div(): 1px rule + ~3px margin top/bottom
                return 7.0
            if h == 4:   # trailing spacer
                return 4.0
            if isinstance(c, ft.Column):
                inner = sum(
                    _est_child_h(cc) for cc in (c.controls or [])
                    if getattr(cc, "visible", True) is not False
                )
                return inner or 32.0
            return 32.0  # section row / checkbox row / action row
        _est_height = 14.0 + sum(_est_child_h(c) for c in children)
        self._translit_popover_close = self._open_popover_at(
            x, y, content, width=280.0, est_height=_est_height)

    def set_chatbox_format_state(self, include_source: bool, reading_only: bool) -> None:
        self._chatbox_include_source = bool(include_source)
        self._chatbox_reading_only = bool(reading_only)

    def _on_pinyin_grouping_toggle(self, value: bool) -> None:
        self._pinyin_word_grouping = value
        if callable(self.on_pinyin_word_grouping_change):
            self.on_pinyin_word_grouping_change(value)
        self._sync_translit_cols()
        with contextlib.suppress(Exception):
            self._reformat_ocr_entries()

    def set_pinyin_word_grouping_state(self, value: bool) -> None:
        self._pinyin_word_grouping = bool(value)
        try:
            self._sync_translit_cols()
        except Exception:
            pass

    def _on_inline_chip_click(self, e, callback, icon: ft.Icon, lbl: ft.Text) -> None:
        chip = e.control
        # Determine new state by checking current icon
        is_now_on = icon.name == ft.Icons.CHECK_BOX_OUTLINE_BLANK
        icon.name = ft.Icons.CHECK_BOX if is_now_on else ft.Icons.CHECK_BOX_OUTLINE_BLANK
        icon.color = _TOGGLE_ON if is_now_on else _TEXT_FAINT
        lbl.color = _TEXT_MUTED if is_now_on else _TEXT_FAINT
        chip.bgcolor = "#2b2d30"
        chip.border = ft.border.all(1, _TOGGLE_ON if is_now_on else "#3f4246")
        chip.update()
        callback(is_now_on)

    def _translit_label(self, script: str | None) -> str:
        key = {
            "pinyin": "dashboard.translit.pinyin",
            "romaji": "dashboard.translit.romaji",
            "romaja": "dashboard.translit.romaja",
        }.get(script or "", "dashboard.translit.latin")  # auto/None → Latin
        return t(key)

    def _translit_vals(self, script: str | None) -> tuple[bool, bool]:
        if script == "pinyin":
            return self.show_pinyin, self.send_pinyin
        if script in ("romaji", "romaja"):
            return self.show_romaji, self.send_romaji
        if script == "auto":
            return (
                self.show_pinyin or self.show_romaji or self.show_latin,
                self.send_pinyin or self.send_romaji or self.send_latin,
            )
        return self.show_latin, self.send_latin

    def _translit_show_cb(self, script: str | None):
        if script == "pinyin":
            return self._on_show_pinyin_toggle
        if script in ("romaji", "romaja"):
            return self._on_show_romaji_toggle
        if script == "auto":
            return self._on_show_romanization_toggle
        return self._on_show_latin_toggle

    def _translit_send_cb(self, script: str | None):
        if script == "pinyin":
            return self._on_send_pinyin_toggle
        if script in ("romaji", "romaja"):
            return self._on_send_romaji_toggle
        if script == "auto":
            return self._on_send_romanization_toggle
        return self._on_send_latin_toggle

    def _refresh_translit_col(self, col: ft.Column, lang_code: str) -> None:
        # Per-row transliteration controls now live on the header cog; keep the placeholder
        # hidden. The cog reads live state (incl. the active reading word) when opened.
        col.visible = False

    def _emit_transliteration_change(self) -> None:
        if callable(self.on_transliteration_change):
            self.on_transliteration_change(
                self.show_pinyin, self.send_pinyin,
                self.show_romaji, self.send_romaji,
                self.show_latin, self.send_latin,
            )

    def _on_show_pinyin_toggle(self, value: bool) -> None:
        self.show_pinyin = value
        self._emit_transliteration_change()
        self._sync_translit_cols()

    def _on_send_pinyin_toggle(self, value: bool) -> None:
        self.send_pinyin = value
        self._emit_transliteration_change()
        self._sync_translit_cols()

    def _on_show_romaji_toggle(self, value: bool) -> None:
        self.show_romaji = value
        self._emit_transliteration_change()
        self._sync_translit_cols()

    def _on_send_romaji_toggle(self, value: bool) -> None:
        self.send_romaji = value
        self._emit_transliteration_change()
        self._sync_translit_cols()

    def _on_show_latin_toggle(self, value: bool) -> None:
        self.show_latin = value
        self._emit_transliteration_change()
        self._sync_translit_cols()

    def _on_send_latin_toggle(self, value: bool) -> None:
        self.send_latin = value
        self._emit_transliteration_change()
        self._sync_translit_cols()

    def _on_show_romanization_toggle(self, value: bool) -> None:
        # Auto Detect: flip every "show" romanization flag so any detected language
        # (Korean→romaja, Chinese→pinyin, Arabic→latin, ...) gets romanized.
        self.show_pinyin = value
        self.show_romaji = value
        self.show_latin = value
        self._emit_transliteration_change()
        self._sync_translit_cols()

    def _on_send_romanization_toggle(self, value: bool) -> None:
        self.send_pinyin = value
        self.send_romaji = value
        self.send_latin = value
        self._emit_transliteration_change()
        self._sync_translit_cols()

    def set_transliteration_flags(
        self,
        show_pinyin: bool,
        send_pinyin: bool,
        show_romaji: bool,
        send_romaji: bool,
        show_latin: bool = False,
        send_latin: bool = False,
    ) -> None:
        self.show_pinyin = show_pinyin
        self.send_pinyin = send_pinyin
        self.show_romaji = show_romaji
        self.send_romaji = send_romaji
        self.show_latin = show_latin
        self.send_latin = send_latin
        self._sync_translit_cols()

    def _auto_translit_should_show(self) -> bool:
        # The generic "Latin" toggle is a fallback for when a spoken/peer language is
        # Auto Detect AND no target already shows a per-language romanization chip.
        # If a target chip exists (e.g. Chinese → "Show Pinyin"), use that instead of
        # showing a second, redundant set.
        auto_present = (not self._source_lang_code) or (not self._peer_source_lang_code)
        if not auto_present:
            return False
        target_scripts = [self._translit_script(self._target_lang_code)] + [
            self._translit_script(c) for c in self._extra_target_lang_codes
        ]
        if any(s is not None for s in target_scripts):
            return False
        return True

    def _refresh_auto_translit(self) -> None:
        col = getattr(self, "_auto_translit_col", None)
        if col is None:
            return
        # Refresh the "auto" chip states, then override visibility (the generic toggle
        # only appears when a spoken/peer language is Auto Detect).
        self._refresh_translit_col(col, "")
        col.visible = False  # auto romanization now lives in the header cog menu
        try:
            if col.page:
                col.update()
        except Exception:
            pass

    def _sync_translit_cols(self) -> None:
        for col, lang in (
            [(self._tgt1_translit_col, self._target_lang_code)]
            + list(zip(self._extra_tgt_translit_cols, self._extra_target_lang_codes))
        ):
            try:
                self._refresh_translit_col(col, lang)
                if col.page:
                    col.update()
            except Exception:
                pass
        self._refresh_auto_translit()

    def _open_peer_source_dialog(self, _=None):
        # No Auto Detect entry here: the "Target language" must be concrete —
        # it drives the typed-message target in the unified view. Voice
        # auto-detection is its own toggle in the options (gear) menu.
        # No disabled entries: this field sets what language the PARTNER
        # speaks (recognition hint). Matching the user's own language is
        # valid — same-language rooms still need transcription.
        modal = LanguageModal(
            page=self.page, languages=self._LANG_OPTIONS,
            on_select=self._on_peer_source_select,
        )
        modal.open(current=self._peer_source_lang_code, recent=self._recent_source_langs)

    def _open_peer_target_dialog(self, _=None):
        modal = LanguageModal(
            page=self.page, languages=self._LANG_OPTIONS,
            on_select=self._on_peer_target_select,
            disabled_codes={self._peer_source_lang_code} if (
                self._peer_source_lang_code and not self._auto_detect_voice) else set(),
        )
        modal.open(current=self._effective_peer_target_lang_code(), recent=self._recent_target_langs)

    def _open_extra_peer_target_dialog(self, idx: int = 0, _e=None):
        if idx >= len(self._extra_peer_target_lang_codes):
            return
        modal = LanguageModal(page=self.page, languages=self._LANG_OPTIONS,
                              on_select=lambda code, i=idx: self._on_extra_peer_target_select(i, code))
        modal.open(current=self._extra_peer_target_lang_codes[idx], recent=self._recent_target_langs)

    # ── Language selection callbacks ─────────────────────────────────────────

    def _apply_unified_target_sync(self) -> None:
        """Unified view: typed messages go out in the PARTNER's language, so
        the (hidden) text target mirrors the Voice 'Translate from' (peer
        speaks). Mirroring the 'Translate to' (reading) language instead would
        make target==source — a no-op that sends typed text untranslated.
        When 'Translate from' is Auto Detect there is no concrete language to
        mirror; the Text Translation card is revealed so the user defines the
        typed-output language themselves."""
        if getattr(self, "_unified_translation", True) and self._peer_source_lang_code:
            self._target_lang_code = self._peer_source_lang_code
        elif (getattr(self, "_unified_translation", True)
              and self._same_lang_family(self._target_lang_code, self._source_lang_code)
              and self._lang_key(self._source_lang_code).split("-")[0] != "en"):
            # r635 (friend safeguard): with the partner on Auto Detect the typed
            # target silently fell back to the stored text target, which on a
            # fresh install is often the user's OWN language — typed text then
            # went out to VRChat untranslated. English is the one universal
            # fallback; an English speaker has none, so that case is left alone.
            logger.info("[Lang] unified typed target equalled the source (%s) with "
                        "Auto Detect partner - falling back to English",
                        self._source_lang_code)
            self._target_lang_code = "en"
        self._refresh_unified_text_card()

    @staticmethod
    def _lang_key(code: str | None) -> str:
        """r635: comparison form of a language code — lower-case, '_' and '-'
        alike ('zh_CN' == 'zh-cn')."""
        return (code or "").strip().lower().replace("_", "-")

    @classmethod
    def _same_lang_family(cls, a: str | None, b: str | None) -> bool:
        """r635: True when two codes name the same language for the typed-
        target safeguard. Exact match after normalising, plus zh-CN / zh-TW /
        zh read as one family (only when BOTH are zh); empty never matches."""
        ka, kb = cls._lang_key(a), cls._lang_key(b)
        if not ka or not kb:
            return False
        if ka == kb:
            return True
        return ka.split("-")[0] == "zh" and kb.split("-")[0] == "zh"

    def _refresh_unified_text_card(self) -> None:
        """Show the Text Translation card when it is meaningful: always in the
        separate layout, and in the unified layout only while the partner's
        language is Auto Detect (typed output needs a manual pick)."""
        card = getattr(self, "_text_section_card", None)
        if card is None:
            return
        # the user's Separate-box toggle ALWAYS wins — Auto Detect used to
        # force the card visible as a "needs a manual pick" escape hatch,
        # which read as the toggle being ignored
        visible = not getattr(self, "_unified_translation", True)
        if card.visible != visible:
            card.visible = visible
            try:
                if card.page:
                    card.update()
            except Exception:
                pass

    def set_unified_translation(self, enabled: bool) -> None:
        """Live-apply the Settings 'Separate text translation' toggle: retitle
        the voice card, reorder/show the Text Translation card, and re-assert
        the typed-target mirror."""
        enabled = bool(enabled)
        if enabled == self._unified_translation:
            return
        if enabled:
            # Going unified: the mirror is about to overwrite the target —
            # remember the separate-mode pick first.
            if self._target_lang_code:
                self._separate_target_pref = self._target_lang_code
        elif self._separate_target_pref:
            # Going separate: restore the remembered pick (e.g. Japanese)
            # instead of leaving the mirrored Target language in place.
            self._target_lang_code = self._separate_target_pref
        self._unified_translation = enabled
        key = ("dashboard.section.translation" if enabled
               else "dashboard.section.voice_translation")
        lbl = getattr(self, "_voice_section_lbl", None)
        if lbl is not None:
            lbl.value = t(key)
            # keep apply_locale() re-translating the right key later
            for i, (l, _k) in enumerate(self._section_header_labels):
                if l is lbl:
                    self._section_header_labels[i] = (l, key)
                    break
        # Unified: primary Translation card on top; separate: classic order.
        try:
            if enabled:
                order = [self._voice_section_card, self._text_section_card]
            else:
                order = [self._text_section_card, self._voice_section_card]
            # r606/r607: everything lives INSIDE the trans card — reorder
            # its children, never reparent them out of it
            self._trans_card.content.controls = [
                self._trans_gd, self._preset_row_container, *order]
            self._middle_section.controls = [self._trans_card]
        except Exception:
            pass
        self._apply_unified_target_sync()
        self._refresh_language_panel()
        self._refresh_language_rows()
        try:
            if self._middle_section.page:
                self._middle_section.update()
        except Exception:
            pass
        # Persist the re-mirrored typed target (no-op when nothing changed).
        self._notify_language_change()

    def _on_source_select(self, lang_code: str):
        self._source_lang_code = lang_code
        if lang_code:  # don't add "Auto" to recent
            self._add_to_recent(lang_code, is_source=True)
        # Unified view: re-assert the typed-target mirror.
        self._apply_unified_target_sync()
        self._update_input_font()
        self._refresh_language_panel()
        self._refresh_language_rows()
        self._notify_language_change()

    def _on_target_select(self, lang_code: str):
        self._target_lang_code = lang_code
        self._add_to_recent(lang_code, is_source=False)
        if not self._unified_translation and lang_code:
            # Remember the separate-mode pick so toggling unified (which
            # mirrors target := Target language) doesn't lose it.
            self._separate_target_pref = lang_code
            if callable(self.on_separate_target_pref_change):
                self.on_separate_target_pref_change(lang_code)
        self._refresh_language_panel()
        self._refresh_language_rows()
        self._notify_language_change()

    def _on_extra_target_select(self, idx: int, lang_code: str):
        if 0 <= idx < len(self._extra_target_lang_codes):
            self._extra_target_lang_codes[idx] = lang_code
        self._add_to_recent(lang_code, is_source=False)
        self._rebuild_extra_tgt_rows()
        self._notify_language_change()

    def _on_peer_source_select(self, lang_code: str):
        self._peer_source_lang_code = lang_code
        if lang_code:  # don't add Auto Detect ("") to recents
            self._add_to_recent(lang_code, is_source=True)
        # Unified view: typed messages follow the partner's language.
        self._apply_unified_target_sync()
        self._refresh_language_panel()
        self._refresh_language_rows()
        self._notify_language_change()

    def _on_peer_target_select(self, lang_code: str):
        # Empty = "follow my language": the peer voice translates into the source
        # ("You Speak") language. Picking your own source language collapses back to
        # that default rather than pinning an explicit (redundant) override.
        self._peer_target_lang_code = "" if lang_code == self._source_lang_code else lang_code
        self._add_to_recent(lang_code, is_source=False)
        self._refresh_language_rows()
        self._notify_language_change()

    def _on_extra_peer_target_select(self, idx: int, lang_code: str):
        if 0 <= idx < len(self._extra_peer_target_lang_codes):
            self._extra_peer_target_lang_codes[idx] = lang_code
        self._add_to_recent(lang_code, is_source=False)
        self._rebuild_extra_peer_tgt_rows()
        self._notify_language_change()

    # ── Extra peer source language (multi-listen) ────────────────────────────

    _MAX_EXTRA_LANGS = 1

    def _on_add_extra_peer_source(self, _=None) -> None:
        if len(self._extra_peer_source_lang_codes) >= self._MAX_EXTRA_LANGS:
            return
        self._extra_peer_source_lang_codes.append("ja")
        self._rebuild_extra_peer_src_rows()
        self._notify_language_change()

    def _on_remove_extra_peer_source(self, idx: int) -> None:
        if 0 <= idx < len(self._extra_peer_source_lang_codes):
            del self._extra_peer_source_lang_codes[idx]
        self._rebuild_extra_peer_src_rows()
        self._notify_language_change()

    def _open_extra_peer_source_dialog(self, idx: int = 0, _e=None):
        if idx >= len(self._extra_peer_source_lang_codes):
            return
        auto_label = t("language.auto", default="Auto Detect")
        langs = [("", auto_label)] + list(self._LANG_OPTIONS)
        modal = LanguageModal(page=self.page, languages=langs,
                              on_select=lambda code, i=idx: self._on_extra_peer_source_select(i, code))
        modal.open(current=self._extra_peer_source_lang_codes[idx], recent=self._recent_source_langs)

    def _on_extra_peer_source_select(self, idx: int, lang_code: str):
        if 0 <= idx < len(self._extra_peer_source_lang_codes):
            self._extra_peer_source_lang_codes[idx] = lang_code
        if lang_code:
            self._add_to_recent(lang_code, is_source=True)
        self._rebuild_extra_peer_src_rows()
        self._notify_language_change()

    def _rebuild_extra_peer_src_rows(self) -> None:
        _BTN_SLOT = 22
        rows: list[ft.Control] = []
        for i, lang_code in enumerate(self._extra_peer_source_lang_codes):
            display = language_name(lang_code) if lang_code else t("language.auto", default="Auto Detect")
            lbl = ft.Text(display, size=12, color=_TEXT_MUTED, no_wrap=True,
                          overflow=ft.TextOverflow.ELLIPSIS, text_align=ft.TextAlign.CENTER, expand=True)
            arrow = ft.Icon(ft.Icons.CHEVRON_RIGHT, size=12, color=_TEXT_FAINT)
            card = ft.Container(
                content=ft.Row([lbl, arrow], spacing=2, vertical_alignment=ft.CrossAxisAlignment.CENTER),
                bgcolor="#2b2d30", border_radius=6, border=ft.border.all(1, "#3f4246"),
                padding=ft.padding.symmetric(horizontal=8, vertical=5), expand=True,
                on_click=lambda _, idx=i: self._open_extra_peer_source_dialog(idx),
                on_hover=lambda e, l=lbl: (
                    setattr(l, "color", _RECV_COLOR if e.data == "true" else _TEXT_MUTED)
                    or (l.update() if l.page else None)
                ),
            )
            minus = ft.Container(
                content=ft.Icon(ft.Icons.REMOVE_CIRCLE_OUTLINE, size=14, color=_TEXT_FAINT),
                on_click=lambda _, idx=i: self._on_remove_extra_peer_source(idx),
                tooltip=t("dashboard.tooltip.remove_peer_lang"), width=_BTN_SLOT,
            )
            rows.append(ft.Row([card, minus], spacing=4, vertical_alignment=ft.CrossAxisAlignment.CENTER))
        self._extra_peer_src_rows_col.controls = rows
        # Auto-detect accepts every language — pinned extras are inert, so
        # hide them (and the +) entirely while it's on; they return on off.
        auto_on = bool(getattr(self, "_auto_detect_voice", False))
        self._extra_peer_src_rows_col.visible = not auto_on
        # At the cap, hide only the + BUTTON — the auto-detect badge shares
        # this slot and must stay reachable (hiding the whole slot left
        # auto-detect stuck ON with no way to turn it off).
        self._peer_src_plus_slot.visible = True
        self._peer_src_plus_btn.visible = (
            not auto_on
            and len(self._extra_peer_source_lang_codes) < self._MAX_EXTRA_LANGS
        )
        try:
            if self._extra_peer_src_rows_col.page:
                self._extra_peer_src_rows_col.update()
            if self._peer_src_plus_slot.page:
                self._peer_src_plus_slot.update()
        except Exception:
            pass

    # ── VRC mute sync toggle ─────────────────────────────────────────────────

    def _on_vrc_mute_sync_click(self, _=None) -> None:
        if not self.is_stt_on:
            return
        self._vrc_mute_sync = not self._vrc_mute_sync
        if self._vrc_mute_sync:
            self._vrc_mute_sync_osc_state = None  # reset synced state; wait for VRChat to re-send
            # Surface the relay risk up front (not just on hover): until VRChat sends the
            # mute state, the mic is transcribed and sent to chat even while muted.
            self._show_mute_sync_relay_warning()
        self._refresh_vrc_mute_sync_btn()
        if callable(self.on_vrc_mute_sync_toggle):
            self.on_vrc_mute_sync_toggle(self._vrc_mute_sync)

    def _show_mute_sync_relay_warning(self) -> None:
        # Defer slightly: enabling Mic Sync often coincides with the mic turning on and
        # the speech-model loading notice, and a snackbar fired in that busy moment can be
        # dropped or immediately overwritten. A short delay (re-checking it's still on)
        # makes the warning reliably appear.
        try:
            if self.page:
                self.page.run_task(self._delayed_mute_sync_warning)
        except Exception:
            pass

    async def _delayed_mute_sync_warning(self) -> None:
        import asyncio
        try:
            await asyncio.sleep(0.8)
        except Exception:
            return
        if not self._vrc_mute_sync or self._vrc_mute_sync_osc_state is not None:
            return  # disabled or already synced in the meantime
        try:
            if self.page:
                self.page.open(ft.SnackBar(
                    ft.Text(t("dashboard.mute_sync.warn_relay"), color=ft.Colors.WHITE),
                    bgcolor="#c47f1a",
                    duration=7000,
                    behavior=ft.SnackBarBehavior.FLOATING,
                    margin=ft.margin.only(bottom=90),
                    padding=20,
                ))
        except Exception:
            pass

    def _set_mic_icon_sync_state(self, mode: str) -> None:
        """MIC row icon = the mute-sync indicator now that the header pill is
        gone: orange pulsing while waiting for VRChat's mute state, green
        pulsing while synced, normal when the feature is off."""
        icon = getattr(self._row_stt, "_icon", None)
        if icon is None:
            return
        icon.color = {"syncing": "#e8a020", "active": _TOGGLE_ON}.get(mode, _TEXT_MUTED)
        # pulse ONLY while waiting for VRChat's mute state — solid green once synced
        self._mic_pulse_mode = "syncing" if mode == "syncing" else "off"
        if mode == "syncing" and not getattr(self, "_mic_pulse_task_on", False):
            self._mic_pulse_task_on = True
            if self.page:
                self.page.run_task(self._mic_pulse_loop)
        if mode != "syncing":
            icon.opacity = 1.0
        with contextlib.suppress(Exception):
            icon.update()

    async def _mic_pulse_loop(self) -> None:
        icon = getattr(self._row_stt, "_icon", None)
        try:
            dim = False
            while getattr(self, "_mic_pulse_mode", "off") != "off":
                dim = not dim
                if icon is not None:
                    icon.opacity = 0.35 if dim else 1.0
                    with contextlib.suppress(Exception):
                        icon.update()
                await asyncio.sleep(0.7)
        finally:
            self._mic_pulse_task_on = False
            if icon is not None:
                icon.opacity = 1.0
                with contextlib.suppress(Exception):
                    icon.update()

    def _refresh_vrc_mute_sync_btn(self) -> None:
        active = self._vrc_mute_sync and self.is_stt_on
        if not self.is_stt_on or not active:
            self._set_mic_icon_sync_state("off")
        elif self._vrc_mute_sync_osc_state is None:
            self._set_mic_icon_sync_state("syncing")
        else:
            self._set_mic_icon_sync_state("active")
        btn = self._vrc_mute_sync_btn
        if not self.is_stt_on:
            # MIC is off — button is inert, show as fully dimmed
            btn.content.color = _TEXT_FAINT
            btn.bgcolor = ft.Colors.TRANSPARENT
            btn.border = ft.border.all(1, "#3a3b3f")
            btn.tooltip = t("dashboard.mute_sync.tooltip.off")
        elif active and self._vrc_mute_sync_osc_state is None:
            # Enabled but waiting for VRChat to send its mute state — show orange "syncing"
            _COLOR = "#e8a020"
            btn.content.color = _COLOR
            btn.bgcolor = "#2a1e08"
            btn.border = ft.border.all(1, _COLOR)
            btn.tooltip = t("dashboard.mute_sync.tooltip.syncing")
        elif active:
            btn.content.color = _TOGGLE_ON
            btn.bgcolor = "#1a2a1a"
            btn.border = ft.border.all(1, _TOGGLE_ON)
            btn.tooltip = t("dashboard.mute_sync.tooltip.active")
        else:
            btn.content.color = _TEXT_FAINT
            btn.bgcolor = ft.Colors.TRANSPARENT
            btn.border = ft.border.all(1, "#3a3b3f")
            btn.tooltip = t("dashboard.mute_sync.tooltip.off")
        try:
            btn.update()
        except Exception:
            pass

    def set_vrc_mute_sync_osc_state(self, muted: bool | None) -> None:
        """Called when VRChat OSC sends a mute state update."""
        self._vrc_mute_sync_osc_state = muted
        self._refresh_vrc_mute_sync_btn()

    # ── Peer voice to chatbox toggle ─────────────────────────────────────────

    def _on_chatbox_peer_btn_click(self, _=None) -> None:
        self._chatbox_send_peer = not self._chatbox_send_peer
        self._refresh_chatbox_peer_btn()
        if callable(self.on_chatbox_send_peer_toggle):
            self.on_chatbox_send_peer_toggle(self._chatbox_send_peer)

    def _on_loopback_right_click(self, e=None) -> None:
        # Same pill style as the OCR/overlay menus: option pills for the
        # all/selected pair (radio), On/Off pill for translation-only —
        # everything applies in place, menu stays open.
        x, y = self._tap_xy(e)

        # ── mode: summary button + inline radio expansion (mirrors the
        # overlay menu's Display/Size controls) ──
        def _mode_summary() -> str:
            return (t("dashboard.loopback.menu.mode.selected_short")
                    if self._loopback_selected_only
                    else t("dashboard.loopback.menu.mode.all_short"))

        _mode_btn_text = ft.Text(
            _mode_summary(), size=11, color=_TOGGLE_ON,
            weight=ft.FontWeight.W_600, no_wrap=True,
            overflow=ft.TextOverflow.ELLIPSIS,
        )
        _mode_btn = ft.Container(
            content=_mode_btn_text,
            padding=ft.padding.symmetric(horizontal=8, vertical=4),
            border_radius=6,
            bgcolor="#1a2e2a",
            border=ft.border.all(1, _TOGGLE_ON),
        )

        _mode_icons: dict[bool, ft.Icon] = {}
        _mode_rows: list[ft.Container] = []
        for _sel, _key in ((False, "dashboard.loopback.menu.all"),
                           (True, "dashboard.loopback.menu.selected")):
            _active = self._loopback_selected_only == _sel
            _icon = ft.Icon(
                ft.Icons.RADIO_BUTTON_CHECKED if _active
                else ft.Icons.RADIO_BUTTON_UNCHECKED,
                size=15, color=_TOGGLE_ON if _active else _TEXT_FAINT,
            )
            _mode_icons[_sel] = _icon

            def _on_mode_row(_ev, _s=_sel):
                if self._loopback_selected_only == _s:
                    return
                try:
                    self._set_loopback_mode(_s)
                except Exception:
                    import logging

                    logging.getLogger(__name__).exception(
                        "[Loopback] mode change failed")
                for _k, _ic in _mode_icons.items():
                    _on = _k == _s
                    _ic.name = (ft.Icons.RADIO_BUTTON_CHECKED if _on
                                else ft.Icons.RADIO_BUTTON_UNCHECKED)
                    _ic.color = _TOGGLE_ON if _on else _TEXT_FAINT
                _mode_btn_text.value = _mode_summary()
                with contextlib.suppress(Exception):
                    _mode_btn_text.update()
                    for _ic in _mode_icons.values():
                        _ic.update()

            _mode_rows.append(ft.Container(
                content=ft.Row(
                    [_icon,
                     ft.Text(t(_key), size=12, color=_TEXT_PRIMARY,
                             expand=True)],
                    spacing=8,
                    vertical_alignment=ft.CrossAxisAlignment.CENTER,
                ),
                padding=ft.padding.only(left=18, right=10, top=6, bottom=6),
                border_radius=5,
                on_click=_on_mode_row,
                on_hover=lambda e: (
                    setattr(e.control, "bgcolor",
                            "#2a3040" if e.data == "true"
                            else ft.Colors.TRANSPARENT)
                    or (e.control.update() if e.control.page else None)
                ),
            ))

        _mode_rows_col = ft.Column(_mode_rows, spacing=0, tight=True,
                                   visible=False)
        _mode_expanded = [False]

        def _toggle_mode(_ev):
            _mode_expanded[0] = not _mode_expanded[0]
            _mode_rows_col.visible = _mode_expanded[0]
            with contextlib.suppress(Exception):
                _mode_rows_col.update()

        _mode_btn.on_click = _toggle_mode

        to_state = [self._loopback_translation_only]
        to_lbl = ft.Text(
            t("settings.option.on") if to_state[0] else t("settings.option.off"),
            size=11,
            color=_TOGGLE_ON if to_state[0] else _TEXT_FAINT,
            weight=ft.FontWeight.W_600,
        )
        to_pill = ft.Container(
            content=to_lbl,
            padding=ft.padding.symmetric(horizontal=8, vertical=4),
            border_radius=6,
            border=ft.border.all(1, _TOGGLE_ON if to_state[0] else "#3a3b3f"),
        )

        def _to_click(_ev):
            to_state[0] = not to_state[0]
            to_lbl.value = (t("settings.option.on") if to_state[0]
                            else t("settings.option.off"))
            to_lbl.color = _TOGGLE_ON if to_state[0] else _TEXT_FAINT
            to_pill.border = ft.border.all(
                1, _TOGGLE_ON if to_state[0] else "#3a3b3f")
            with contextlib.suppress(Exception):
                to_lbl.update()
                to_pill.update()
            try:
                self._toggle_loopback_translation_only()
            except Exception:
                import logging

                logging.getLogger(__name__).exception(
                    "[Loopback] translation-only toggle failed")

        to_pill.on_click = _to_click

        content = ft.Container(
            content=ft.Column(
                [
                    ft.Container(
                        content=ft.Row(
                            [ft.Text(t("dashboard.loopback.menu.mode"),
                                     size=11, color=_TEXT_MUTED),
                             ft.Container(
                                 content=ft.Icon(ft.Icons.INFO_OUTLINE,
                                                 size=11, color=_TEXT_FAINT),
                                 tooltip=t(
                                     "dashboard.loopback.menu.mode.tooltip"),
                                 padding=ft.padding.only(left=3),
                             ),
                             ft.Container(expand=True),
                             _mode_btn],
                            spacing=8,
                            vertical_alignment=ft.CrossAxisAlignment.CENTER,
                        ),
                        padding=ft.padding.only(left=10, right=10, top=8,
                                                bottom=2),
                    ),
                    _mode_rows_col,
                    ft.Container(
                        content=ft.Row(
                            [ft.Text(t("dashboard.loopback.menu.translation_only"),
                                     size=11, color=_TEXT_MUTED),
                             ft.Container(
                                 content=ft.Icon(ft.Icons.INFO_OUTLINE,
                                                 size=11, color=_TEXT_FAINT),
                                 tooltip=t(
                                     "dashboard.loopback.menu"
                                     ".translation_only.tooltip"),
                                 padding=ft.padding.only(left=3),
                             ),
                             ft.Container(expand=True),
                             to_pill],
                            spacing=8,
                            vertical_alignment=ft.CrossAxisAlignment.CENTER,
                        ),
                        padding=ft.padding.only(left=10, right=10, top=4,
                                                bottom=2),
                    ),
                    ft.Container(height=6),
                ],
                spacing=0,
                tight=True,
                horizontal_alignment=ft.CrossAxisAlignment.STRETCH,
            ),
        )
        self._loopback_popover_close = self._open_popover_at(
            x, y, content, width=300.0)

    def _set_loopback_mode(self, selected_only: bool) -> None:
        self._loopback_selected_only = bool(selected_only)
        if callable(self.on_loopback_mode_change):
            self.on_loopback_mode_change(self._loopback_selected_only)

    def _toggle_loopback_translation_only(self) -> None:
        self._loopback_translation_only = not self._loopback_translation_only
        if callable(self.on_loopback_translation_only_change):
            self.on_loopback_translation_only_change(self._loopback_translation_only)

    def _refresh_chatbox_peer_btn(self) -> None:
        active = self._chatbox_send_peer
        btn = self._chatbox_peer_btn
        btn.content.color = _TOGGLE_ON if active else _TEXT_FAINT
        btn.bgcolor = "#1a2a1a" if active else ft.Colors.TRANSPARENT
        btn.border = ft.border.all(1, _TOGGLE_ON if active else "#3a3b3f")
        try:
            btn.update()
        except Exception:
            pass

    # ── Echo preview toggle ──────────────────────────────────────────────────

    def _on_echo_preview_toggle(self, _=None) -> None:
        self._show_pending_echo = not self._show_pending_echo
        btn = self._echo_preview_btn
        active = self._show_pending_echo
        btn.content.color = _TOGGLE_ON if active else _TEXT_FAINT
        btn.bgcolor = "#1a2a1a" if active else ft.Colors.TRANSPARENT
        btn.border = ft.border.all(1, _TOGGLE_ON if active else "#3a3b3f")
        try:
            btn.update()
        except Exception:
            pass

    def _swap_languages(self, _=None):
        self._source_lang_code, self._target_lang_code = self._target_lang_code, self._source_lang_code
        self._update_input_font()
        self._refresh_language_panel()
        self._refresh_language_rows()
        self._notify_language_change()

    def _swap_peer_languages(self, _=None):
        src = self._effective_peer_source_lang_code()
        tgt = self._effective_peer_target_lang_code()
        self._peer_source_lang_code = tgt
        self._peer_target_lang_code = src
        self._refresh_language_rows()
        self._notify_language_change()

    def _add_to_recent(self, lang_code: str, is_source: bool) -> None:
        recent = self._recent_source_langs if is_source else self._recent_target_langs
        if lang_code in recent:
            recent.remove(lang_code)
        recent.insert(0, lang_code)
        if len(recent) > 6:
            recent.pop()
        if self.on_recent_languages_change:
            self.on_recent_languages_change(self._recent_source_langs, self._recent_target_langs)

    def _log_presets(self, where: str) -> None:
        with contextlib.suppress(Exception):
            logger.info("[PresetDbg] %s active=%d data=%s extras=%s psrc=%s live_psrc=%s",
                        where, self._active_preset,
                        [p.get("targets") for p in self._preset_data],
                        self._extra_target_lang_codes,
                        [p.get("peer_src_extras") for p in self._preset_data],
                        self._extra_peer_source_lang_codes)

    def _stash_active_preset(self) -> None:
        self._log_presets("stash")
        # Every language mutation records the ACTIVE preset's full state
        # immediately. Previously only the tab-switch handler stashed it, so
        # any other path that touched the live language fields (extra-target
        # add/remove, syncs) could smear one preset's extras onto another.
        with contextlib.suppress(Exception):
            self._preset_data[self._active_preset] = {
                "source": self._source_lang_code,
                "targets": [self._target_lang_code] + list(self._extra_target_lang_codes),
                "peer_source": self._peer_source_lang_code,
                "peer_target": self._peer_target_lang_code,
                "peer_src_extras": list(self._extra_peer_source_lang_codes),
                "peer_tgt_extras": list(self._extra_peer_target_lang_codes),
            }

    def _notify_language_change(self):
        self._stash_active_preset()
        # TEMP diagnostic (r251): a language flip was observed at startup with
        # no user input — log the caller chain of every notify so the next
        # occurrence identifies itself. Cheap; remove once the phantom is found.
        try:
            import traceback as _tb
            _frames = _tb.extract_stack(limit=6)[:-1]
            logger.info("[LangNotify] via %s", " <- ".join(
                f"{f.name}:{f.lineno}" for f in reversed(_frames)))
        except Exception:
            pass
        if self.on_language_change:
            self.on_language_change(
                self._source_lang_code,
                self._target_lang_code,
                self._peer_source_lang_code,
                # Persist the RAW peer target — empty means "follow my language"
                # (the hub falls back to source). Persisting the *effective* value
                # would bake the current source in as a concrete pin, so e.g. being
                # on an English preset once would permanently pin peer→English even
                # after switching to a Chinese preset. See Hub._target_language_for.
                self._peer_target_lang_code,
                self._active_preset,
                list(self._extra_target_lang_codes),
                list(self._extra_peer_source_lang_codes),
                list(self._extra_peer_target_lang_codes),
            )

    def _effective_peer_source_lang_code(self) -> str:
        return self._peer_source_lang_code  # empty string = auto-detect by backend

    def _effective_peer_target_lang_code(self) -> str:
        return self._peer_target_lang_code or self._source_lang_code

    def _lang_card_tooltip(self, lang_code: str, *, kind: str) -> str:
        """Tooltip for a language card; explains what the language setting does.

        kind: "self" | "peer" | "target" | "peer_target".
        """
        if not lang_code:
            # Only spoken-language cards (self/peer) can be Auto Detect.
            return t("dashboard.lang.autodetect.peer" if kind == "peer" else "dashboard.lang.autodetect.self")
        key = {
            "self": "dashboard.lang.fixed.self",
            "peer": "dashboard.lang.fixed.peer",
            "target": "dashboard.lang.fixed.target",
            "peer_target": "dashboard.lang.fixed.peer_target",
        }.get(kind, "dashboard.lang.fixed.self")
        return t(key, language=language_name(lang_code))

    def _refresh_language_rows(self) -> None:
        # With voice auto-detect on, the picker shows "Auto Detect" — the
        # pinned language is inert for incoming voice while the flag is set.
        src_name = (
            language_name("") if self._auto_detect_voice
            else language_name(self._effective_peer_source_lang_code())
        )
        tgt_name = language_name(self._effective_peer_target_lang_code())
        self._peer_src_card.content.controls[0].value = src_name
        self._peer_tgt_card.content.controls[0].value = tgt_name
        self._peer_src_card.tooltip = self._lang_card_tooltip(self._peer_source_lang_code, kind="peer")
        self._peer_tgt_card.tooltip = self._lang_card_tooltip(
            self._effective_peer_target_lang_code(), kind="peer_target"
        )
        self._rebuild_extra_peer_tgt_rows()
        for ctrl in (self._peer_src_card, self._peer_tgt_card):
            try:
                ctrl.update()
            except Exception:
                pass
        # Show/hide the generic romanization toggle based on Auto Detect state.
        self._refresh_auto_translit()

    # ── Compatibility: old callers used language_card ─────────────────────────
    def _refresh_language_card(self) -> None:
        self._refresh_language_rows()

    # ── Public API ───────────────────────────────────────────────────────────

    def set_status(self, status: str) -> None:
        self.is_connected = status == "connected"
        self.display_card.set_status(status, font_family=self._ui_font())

    def set_languages_from_codes(
        self,
        source_code: str,
        target_code: str,
        peer_source_code: str = "",
        peer_target_code: str = "",
        active_preset: int = 0,
        presets: list[dict] | None = None,
    ) -> None:
        self._source_lang_code = source_code
        self._target_lang_code = target_code
        self._peer_source_lang_code = peer_source_code
        self._peer_target_lang_code = peer_target_code
        self._active_preset = max(0, min(active_preset, 2))
        if presets:
            self._preset_data = [
                {
                    "source": p.get("source", "en"),
                    "targets": p.get("targets", ["zh-CN"]),
                    "peer_source": p.get("peer_source", ""),
                    "peer_target": p.get("peer_target", ""),
                    "peer_src_extras": list(p.get("peer_src_extras", [])),
                    "peer_tgt_extras": list(p.get("peer_tgt_extras", [])),
                }
                for p in presets[:3]
            ]
            while len(self._preset_data) < 3:
                self._preset_data.append({"source": "en", "targets": ["en"]})
        # Restore extra targets and peer languages from active preset
        self._log_presets("set_languages_from_codes")
        active = self._preset_data[self._active_preset]
        targets = active.get("targets", [target_code])
        self._extra_target_lang_codes = list(targets[1:])
        if active.get("peer_source", "") or active.get("peer_target", ""):
            self._peer_source_lang_code = active.get("peer_source", "")
            self._peer_target_lang_code = active.get("peer_target", "")
        # Unified view: the (hidden) text target mirrors the partner's
        # language. When the persisted target disagrees with the mirror (e.g.
        # settings written by an older build), push the corrected value back —
        # otherwise the hub keeps translating typed text into the stale
        # target. Converges: the second sync pass produces no diff.
        self._apply_unified_target_sync()
        self._extra_peer_source_lang_codes = list(active.get("peer_src_extras", []))
        self._extra_peer_target_lang_codes = list(active.get("peer_tgt_extras", []))
        if self._target_lang_code != target_code:
            self._notify_language_change()
        self._update_input_font()
        self._refresh_language_panel()
        self._refresh_language_rows()
        with contextlib.suppress(Exception):
            self._rebuild_extra_peer_src_rows()
            self._rebuild_extra_peer_tgt_rows()

    def set_translation_enabled(self, enabled: bool) -> None:
        self.is_translation_on = bool(enabled)
        if self.is_translation_on:
            self._translation_showing_warning = False
        self._sync_translation_button_state()

    def set_stt_enabled(self, enabled: bool) -> None:
        self.is_stt_on = bool(enabled)
        if self.is_stt_on:
            self._stt_showing_warning = False
        self._sync_stt_button_state()

    def set_overlay_peer_contract(self, contract: OverlayPeerConsumerContract) -> None:
        self._overlay_peer_contract = contract
        self._sync_overlay_peer_buttons()
        # At launch the model-loading notice can arrive BEFORE this contract does, so
        # the peer intent wasn't known yet and the loading ring stayed a grey dot.
        # Now that the intent is known, start the ring if a load is underway.
        row = getattr(self, "_row_peer", None)
        if (
            row is not None
            and not row.is_loading
            and self._local_stt_notice_status == "loading"
        ):
            self._drive_peer_loading_ring(None, "loading", None)

    def set_translation_needs_key(self, needs_key: bool, *, update_ui: bool = True) -> None:
        self.translation_needs_key = bool(needs_key)
        if update_ui and not self.is_translation_on:
            self._translation_showing_warning = bool(needs_key)
            self._sync_translation_button_state()

    def set_stt_needs_key(self, needs_key: bool, *, update_ui: bool = True) -> None:
        self.stt_needs_key = bool(needs_key)
        if update_ui and not self.is_stt_on:
            self._stt_showing_warning = bool(needs_key)
            self._sync_stt_button_state()

    def set_stt_error_state(self, error: bool) -> None:
        """Show red error dot on MIC button (e.g. model failed to load)."""
        self._stt_showing_error = bool(error)
        self._sync_stt_button_state()

    def set_peer_error_state(self, error: bool) -> None:
        """Show red error dot on PEER button (e.g. model failed to load)."""
        self._peer_showing_error = bool(error)
        self._sync_overlay_peer_buttons()

    def set_display_text(
        self,
        text: str,
        *,
        language_code: str | None = None,
        is_error: bool = False,
        update_id: str | None = None,
        origin_wall_clock_ms: int | None = None,
        utterance_id: object | None = None,
        channel: str | None = None,
        source_text_len: int | None = None,
        transcript_kind: str | None = None,
        should_log: bool = False,
        debug_prefix: str | None = None,
    ) -> None:
        # Untranslated finals reach the chat log via the hub's TRANSLATION_SKIPPED
        # event only. Appending here too printed every line twice with TRANS off
        # (this pre-r255 fallback + the r255 event were both writing).
        font_family = font_for_language(language_code) if language_code else self._ui_font()
        self.display_card.set_display(
            text,
            is_error=is_error,
            font_family=font_family,
            runtime_log_detailed=self.runtime_log_detailed,
            update_id=update_id,
            origin_wall_clock_ms=origin_wall_clock_ms,
            utterance_id=utterance_id,
            channel=channel,
            source_text_len=source_text_len,
            transcript_kind=transcript_kind,
            should_log=should_log,
            debug_prefix=debug_prefix,
        )

    def set_display_translation_text(
        self,
        text: str | None,
        *,
        language_code: str | None = None,
        update_id: str | None = None,
        origin_wall_clock_ms: int | None = None,
        utterance_id: object | None = None,
        channel: str | None = None,
        session_scope: str | None = None,
        source_text_hash: str | None = None,
        source_text_len: int | None = None,
        logical_turn_key: str | None = None,
        debug_prefix: str | None = None,
    ) -> None:
        font_family = font_for_language(language_code) if language_code else self._ui_font()
        self.display_card.set_display_translation(
            text,
            font_family=font_family,
            runtime_log_detailed=self.runtime_log_detailed,
            update_id=update_id,
            origin_wall_clock_ms=origin_wall_clock_ms,
            utterance_id=utterance_id,
            channel=channel,
            session_scope=session_scope,
            source_text_hash=source_text_hash,
            source_text_len=source_text_len,
            logical_turn_key=logical_turn_key,
            debug_prefix=debug_prefix,
        )

    def set_managed_auth_pending(self, pending: bool) -> None:
        self._managed_auth_pending = bool(pending)
        self._sync_notice()

    def set_local_stt_notice(self, status: str | None, percent: int | None = None,
                             channel: str = "self") -> None:
        # r635: called from the STT model-load thread — the notice strip and the
        # peer loading ring are mounted controls, so the whole call hops to the loop
        if self._ui_hop(functools.partial(self.set_local_stt_notice, status, percent,
                                          channel=channel)):
            return
        previous_status = self._local_stt_notice_status
        self._local_stt_notice_status = status
        self._local_stt_notice_percent = percent if status == "downloading" else None
        self._sync_notice()
        # The loading RING lives on the PEER row. Only a real PEER model load,
        # a shared model DOWNLOAD, or a clear should drive it — a SELF (mic)
        # model 'loading' must never paint the peer row.
        if channel == "peer" or status in ("downloading", None):
            self._drive_peer_loading_ring(previous_status, status, percent)

    # ── Determinate loading ring for the PEER row ────────────────────────────
    # Downloads report a real percent; the in-memory model LOAD is a single native
    # call with no progress signal, so we animate a time-based estimate (measured
    # from the previous load) that approaches ~95% and snaps to full when ready.

    def _peer_intent_enabled(self) -> bool:
        with contextlib.suppress(Exception):
            contract = self._overlay_peer_contract
            if contract is not None:
                return bool(contract.peer.intent_enabled)
        return False

    def _drive_peer_loading_ring(
        self, previous_status: str | None, status: str | None, percent: int | None
    ) -> None:
        row = getattr(self, "_row_peer", None)
        if row is None:
            return
        if status == "downloading":
            if row.is_loading and percent is not None:
                row.set_loading(True, max(1, min(100, percent)) / 100.0)
            return
        if status == "loading":
            if previous_status == "loading":
                return
            ring_was_visible = row.is_loading
            # Auto-show the ring when the model loads without a click (e.g. peer was
            # restored ON at launch). Optimistic when the contract hasn't arrived yet
            # (startup ordering): show the ring now rather than a second late; if peer
            # turns out to be off, the first contract sync flips it to the normal dot.
            intent_known = self._overlay_peer_contract is not None
            if not ring_was_visible and (not intent_known or self._peer_intent_enabled()):
                row.set_loading(True, 0.02)
            now = time.monotonic()
            resume_deadline = getattr(self, "_stt_load_resume_deadline", 0.0)
            started = getattr(self, "_stt_load_started_at", None)
            # Continue the previous fill only if the ring was actually ON SCREEN for
            # it — otherwise (e.g. it just auto-showed) start the clock fresh so the
            # ring rises from empty instead of popping in half-filled.
            if not ring_was_visible or not (started is not None and now < resume_deadline):
                self._stt_load_started_at = now
            self._stt_load_resume_deadline = 0.0
            if self.page is not None and row.is_loading:
                with contextlib.suppress(Exception):
                    self.page.run_task(self._animate_peer_load_ring)
            return
        if previous_status == "loading":
            # Don't snap/reset immediately: the self + peer models load back-to-back
            # and each fires its own loading cycle — a short grace window fuses them
            # into ONE continuous fill instead of the ring visibly restarting.
            self._stt_load_resume_deadline = time.monotonic() + 1.5
            if self.page is not None:
                with contextlib.suppress(Exception):
                    self.page.run_task(self._finish_peer_load_ring_after_grace)

    async def _finish_peer_load_ring_after_grace(self) -> None:
        await asyncio.sleep(1.5)
        if self._local_stt_notice_status == "loading":
            return  # another load resumed the pass — it will finish it
        row = getattr(self, "_row_peer", None)
        started = getattr(self, "_stt_load_started_at", None)
        if started is not None:
            self._last_stt_load_duration_s = max(
                0.5, min(30.0, time.monotonic() - started)
            )
            self._stt_load_started_at = None
        self._stt_load_resume_deadline = 0.0
        if row is not None and row.is_loading:
            row.set_loading(True, 1.0)
            # The full ring may only hold BRIEFLY: peer state syncs fire on changes
            # only, so if the peer sits in its idle/warning state, no set_state ever
            # arrives and the ring stays on screen forever (observed: stuck full
            # orange ring for 20+ minutes). Release to the real dot state shortly.
            self._peer_ring_release_gen = getattr(self, "_peer_ring_release_gen", 0) + 1
            if self.page is not None:
                with contextlib.suppress(Exception):
                    self.page.run_task(self._release_peer_ring_after_hold)

    async def _release_peer_ring_after_hold(self) -> None:
        generation = getattr(self, "_peer_ring_release_gen", 0)
        await asyncio.sleep(6.0)
        if generation != getattr(self, "_peer_ring_release_gen", 0):
            return  # a newer load pass owns the ring now
        if self._local_stt_notice_status == "loading":
            return
        row = getattr(self, "_row_peer", None)
        if row is None or not row.is_loading:
            return
        row.set_loading(False)
        # Restore the true contract-driven dot color (green when ready, orange while
        # becoming-ready/idle) instead of leaving the completed ring on screen.
        with contextlib.suppress(Exception):
            self._sync_overlay_peer_buttons()

    async def _animate_peer_load_ring(self) -> None:
        row = getattr(self, "_row_peer", None)
        if row is None or getattr(self, "_peer_ring_anim_running", False):
            return
        self._peer_ring_anim_running = True
        try:
            estimate = max(1.0, float(getattr(self, "_last_stt_load_duration_s", 4.0)))
            # Asymptotic fill: halves the remaining distance roughly every 45% of the
            # estimated duration — smooth, never stalls at a hard cap. The loop also
            # spans the grace window between back-to-back loads so the fill never dips.
            half_life = estimate * 0.45
            # 20 updates/s so the fill reads as continuous motion rather than stepping.
            while row.is_loading and (
                self._local_stt_notice_status == "loading"
                or time.monotonic() < getattr(self, "_stt_load_resume_deadline", 0.0)
            ):
                started = getattr(self, "_stt_load_started_at", None)
                if started is None:
                    break
                elapsed = time.monotonic() - started
                fraction = 1.0 - (0.5 ** (elapsed / half_life))
                row.set_loading(True, min(0.95, fraction))
                await asyncio.sleep(0.05)
        finally:
            self._peer_ring_anim_running = False
            # Belt-and-braces: however the animator exits (including toggle races that
            # bypass the grace/snap path), make sure the ring is eventually released
            # back to the contract-driven dot instead of sticking forever.
            self._peer_ring_release_gen = getattr(self, "_peer_ring_release_gen", 0) + 1
            if self.page is not None:
                with contextlib.suppress(Exception):
                    self.page.run_task(self._release_peer_ring_after_hold)

    def _int8_unreliable(self) -> bool:
        """r356: does this machine's int8 arithmetic actually work?

        Cached: the answer cannot change while the app is running.
        """
        cached = getattr(self, "_int8_verdict", None)
        if cached is None:
            try:
                from puripuly_heart.core.system_info import cpu_int8_support

                cached = cpu_int8_support()
            except Exception:
                cached = "unknown"
            self._int8_verdict = cached
        return cached == "emulated"

    def _current_local_stt_notice(self) -> tuple[str | None, str | None]:
        status = self._local_stt_notice_status
        if status is None:
            # r356: nothing else to report, so surface the standing problem if
            # there is one. A user whose recogniser returns fluent nonsense
            # needs to be told in the app, in their own language -- pointing
            # them at a log file tells them nothing.
            if self._int8_unreliable():
                return t("dashboard.local_stt_notice_int8"), "error"
            return None, None
        # "Loading speech model" shows NO banner at all anymore — the PEER
        # row's loading ring already communicates it (user preference).
        # Downloads/errors stay visible (rare and actionable).
        if status == "loading":
            return None, None
        notice_key_by_status = {
            "missing": "dashboard.local_stt_notice_missing",
            "invalid": "dashboard.local_stt_notice_invalid",
            "downloading": "dashboard.local_stt_notice_downloading",
            "download_failed": "dashboard.local_stt_notice_download_failed",
            "loading": "dashboard.local_stt_notice_loading",
        }
        tone_by_status = {
            "missing": "warning",
            "invalid": "warning",
            "downloading": "info",
            "download_failed": "error",
            "loading": "info",
        }
        notice_key = notice_key_by_status.get(status)
        if notice_key is None:
            return None, None
        notice_text = (
            t("dashboard.local_stt_notice_downloading_progress", percent=self._local_stt_notice_percent)
            if status == "downloading" and self._local_stt_notice_percent is not None
            else t(notice_key)
        )
        return notice_text, tone_by_status.get(status)

    def _current_overlay_failure_notice(self) -> tuple[str | None, str | None]:
        contract = self._overlay_peer_contract
        if contract is None:
            return None, None
        overlay = contract.overlay
        if overlay.state != "warning" or not overlay.failure_reason:
            return None, None
        status_text = t("settings.overlay.status.failed", default="failed")
        reason_text = t(f"settings.overlay.failure.{overlay.failure_reason}", default=overlay.failure_reason)
        if overlay.failure_reason in OVERLAY_FAILURE_REASON_ONLY_NOTICE_REASONS:
            return reason_text, "error"
        return (
            t("settings.overlay.status.failed_with_reason", status=status_text, reason=reason_text, default=f"{status_text}: {reason_text}"),
            "error",
        )

    def _sync_notice(self) -> None:
        # Also forward to hidden display_card for any controller that reads it
        if hasattr(self, "display_card"):
            if self._managed_auth_pending:
                self.display_card.set_notice(t("dashboard.managed_auth_pending"), "info")
            else:
                notice_text, tone = self._current_local_stt_notice()
                if notice_text is None:
                    notice_text, tone = self._current_overlay_failure_notice()
                if notice_text is None and self._visible_account_notice():
                    notice_text, tone = self._visible_account_notice(), "error"
                self.display_card.set_notice(notice_text, tone)

        # Show notice in visible strip
        if not hasattr(self, "_notice_strip"):
            return
        if self._managed_auth_pending:
            self._show_notice(t("dashboard.managed_auth_pending"), "info")
            return
        notice_text, tone = self._current_local_stt_notice()
        if notice_text is not None:
            self._show_notice(notice_text, tone)
            return
        notice_text, tone = self._current_overlay_failure_notice()
        dismissable = False
        if notice_text is None and self._visible_account_notice():
            notice_text, tone = self._visible_account_notice(), "error"
            dismissable = True
        self._show_notice(notice_text, tone, dismissable=dismissable)

    def _show_notice(
        self, text: str | None, tone: str | None, *, dismissable: bool = False
    ) -> None:
        if not hasattr(self, "_notice_strip"):
            return
        close_btn = getattr(self, "_notice_close_btn", None)
        if close_btn is not None:
            close_btn.visible = bool(text) and dismissable
        if not text:
            self._notice_strip.visible = False
            self._notice_download_btn.visible = False
        else:
            color = _TOGGLE_WARNING if tone == "warning" else (
                "#cf4040" if tone == "error" else _TOGGLE_ON
            )
            self._notice_text_ctrl.value = text
            self._notice_text_ctrl.color = color
            # Attached top bar; tone lives in the bottom border.
            self._notice_strip.bgcolor = "#2b3032"
            self._notice_strip.border = ft.border.only(
                bottom=ft.BorderSide(1, ft.Colors.with_opacity(0.55, color))
            )
            self._notice_strip.visible = True
            # Show download button when model is missing or download failed
            show_dl = self._local_stt_notice_status in ("missing", "invalid", "download_failed")
            self._notice_download_btn.visible = show_dl
        try:
            self._notice_strip.update()
        except Exception:
            pass

    def apply_locale(self) -> None:
        # r495: the MIC/PEER model sublabels are set once via provider_label()
        # and kept as literal strings — re-derive them so a UI language switch
        # doesn't leave "(Local)" in the previous language.
        with contextlib.suppress(Exception):
            from puripuly_heart.ui.i18n import provider_label

            _stt_val = getattr(self, "_current_stt_provider_value", "")
            if _stt_val:
                self.set_stt_provider_label(provider_label(_stt_val), _stt_val)
            _peer_val = getattr(self, "_current_peer_stt_provider_value", "")
            if _peer_val:
                self.set_peer_stt_provider_label(provider_label(_peer_val), _peer_val)
        # r377: the find bar is built with the rest of the dashboard, which
        # happens BEFORE the saved locale is applied — so without this its
        # placeholder and button tooltips are English for the whole session,
        # however the UI language is set.
        _find_hint = t("dashboard.find.hint")
        if self._find_field is not None and _find_hint != "dashboard.find.hint":
            with contextlib.suppress(Exception):
                self._find_field.hint_text = _find_hint
        for _btn, _key in getattr(self, "_find_buttons", ()):
            _label = t(_key)
            if _label != _key:
                with contextlib.suppress(Exception):
                    _btn.tooltip = _label

        self._row_stt.set_label(t("dashboard.stt_label"))
        self._row_peer.set_label(t("dashboard.peer_label"))
        self._row_trans.set_label(t("dashboard.trans_label"))
        self._row_overlay.set_label(t("dashboard.overlay_label"))
        if hasattr(self, "_mini_stt_btn"):
            self._mini_stt_btn.set_tooltip(t("dashboard.stt_label"))
            self._mini_peer_btn.set_tooltip(t("dashboard.peer_label"))
            self._mini_trans_btn.set_tooltip(t("dashboard.trans_label"))
        self._sync_stt_button_state()
        self._sync_translation_button_state()
        self._sync_overlay_peer_buttons()
        self.display_card.apply_locale(
            display_font_family=self._ui_font(),
            input_font_family=None,
        )
        if hasattr(self, "_msg_input"):
            self._msg_input.hint_text = t("display.input_hint")
            try:
                self._msg_input.update()
            except Exception:
                pass
        for _attr, _key in (
            ("_lbl_your_language", "dashboard.your_language"),
            ("_lbl_translate_to", "dashboard.translate_to"),
            ("_lbl_you_speak", "dashboard.you_speak"),
            ("_chat_header_label", "dashboard.chat"),
        ):
            _lbl = getattr(self, _attr, None)
            if _lbl is not None:
                _lbl.value = t(_key)
                try:
                    _lbl.update()
                except Exception:
                    pass
        # Chat-header pill buttons are built once with t(); re-translate them here so a
        # runtime UI-language change updates them too (their refresh methods only touch
        # color/state, not the text).
        for _btn_attr, _btn_key in (
            ("_vrc_mute_sync_btn", "dashboard.button.mute_sync"),
            ("_chatbox_peer_btn", "dashboard.button.loopback"),
            ("_filter_peer_btn", "dashboard.button.target_langs_only"),
        ):
            _btn = getattr(self, _btn_attr, None)
            _content = getattr(_btn, "content", None)
            if _content is not None and hasattr(_content, "value"):
                _content.value = t(_btn_key)
                try:
                    _content.update()
                except Exception:
                    pass
        _ov_hdr = getattr(self, "_overlay_header_text", None)
        if _ov_hdr is not None:
            _ov_hdr.value = t("dashboard.button.overlay")
            try:
                _ov_hdr.update()
            except Exception:
                pass
        # "Peer voice" panel label + "Clear" chat button (both built inline / once).
        _peer_lbl = getattr(self, "_lbl_peer_voice", None)
        if _peer_lbl is not None:
            _peer_lbl.value = t("dashboard.language.peer")
            try:
                _peer_lbl.update()
            except Exception:
                pass
        _clear_btn = getattr(self, "_chat_clear_button", None)
        if _clear_btn is not None:
            _clear_btn.text = t("dashboard.clear")
            try:
                _clear_btn.update()
            except Exception:
                pass
        for _hdr, _key in getattr(self, "_section_header_labels", []):
            _hdr.value = t(_key)
            try:
                _hdr.update()
            except Exception:
                pass
        # Re-localize tooltips that were set once at construction. Flet tooltips don't
        # re-evaluate t() on a runtime UI-language change, so the MIC/PEER/TRANS rows and
        # the Loopback/Overlay buttons kept their startup-language hover text until now.
        # (Mute Sync, the overlay lock, and the VR/PC chip refresh via the _sync_* calls
        # above, which rebuild their state-dependent tooltips.)
        try:
            self._refresh_stt_tooltip()
            self._refresh_trans_tooltip()
            self._refresh_peer_tooltip()
        except Exception:
            pass
        for _ctrl, _key in getattr(self, "_static_tooltip_registry", []):
            try:
                _ctrl.tooltip = t(_key)
                _ctrl.update()
            except Exception:
                pass
        if hasattr(self, "_peer_src_card"):
            # Re-localize BOTH the self language cards/tabs (favorites panel) and the
            # peer row. Previously only the peer row refreshed on a UI-language change,
            # so the favorites' self source/target names stayed in the old language
            # until the user switched preset tabs and back (which calls both).
            self._refresh_language_panel()
            self._refresh_language_rows()
        if self._stt_showing_warning:
            self.set_display_text(t("dashboard.warn_stt_key"))
        elif self._translation_showing_warning:
            self.set_display_text(t("dashboard.warn_llm_key"))

    def set_recent_languages(self, source: list[str], target: list[str]) -> None:
        self._recent_source_langs = list(source)[:6]
        self._recent_target_langs = list(target)[:6]

    def _update_input_font(self) -> None:
        self.display_card.set_input_font(None)
        if hasattr(self, "_msg_input"):
            self._msg_input.text_style = ft.TextStyle(font_family="")
            try:
                self._msg_input.update()
            except Exception:
                pass

    def _ui_font(self) -> str | None:
        return font_for_language(get_locale())
