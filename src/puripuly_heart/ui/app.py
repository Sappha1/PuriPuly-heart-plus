import asyncio
import contextlib
import copy
import inspect
import logging
import tempfile
import time
import webbrowser
from pathlib import Path

import flet as ft

from puripuly_heart.config.llm_profiles import (
    get_openrouter_selection_alias_for_model_and_source,
    profile_for_alias,
)
from puripuly_heart.config.settings import (
    AppSettings,
    LLMProviderName,
    OpenRouterCredentialSource,
    OpenRouterLLMModel,
    OpenRouterProviderRouting,
    OpenRouterSelectionAlias,
    TranslationConnection,
    effective_show_peer_original,
    save_settings,
)
from puripuly_heart.core.discord_oauth_loopback import (
    render_discord_oauth_callback_completion_page,
)
from puripuly_heart.core.language import get_stt_compatibility_warning
from puripuly_heart.core.managed_openrouter_release import TalkTogetherPassStatus
from puripuly_heart.core.updater import check_for_update
from puripuly_heart.ui.components.debug_preview_panel import DebugPreviewPanel
from puripuly_heart.ui.components.discord_managed_auth_dialog import DiscordManagedAuthDialog
from puripuly_heart.ui.components.local_qwen_hallucination_dialog import (
    LocalQwenHallucinationDialog,
)
from puripuly_heart.ui.components.microphone_test_dialog import MicrophoneTestDialog
from puripuly_heart.ui.components.peer_translation_eula_dialog import PeerTranslationEulaDialog
from puripuly_heart.ui.controller import GuiController
from puripuly_heart.ui.fonts import font_for_language, register_fonts
from puripuly_heart.ui.i18n import (
    get_locale,
    language_name,
    t,
)
from puripuly_heart.ui.theme import (
    COLOR_BACKGROUND,
    COLOR_PRIMARY,
    COLOR_SUCCESS,
    get_app_theme,
)
from puripuly_heart.ui.views.about import AboutView
from puripuly_heart.ui.views.dashboard import DashboardView
from puripuly_heart.ui.views.logs import LogsView
from puripuly_heart.ui.views.settings import SettingsView

logger = logging.getLogger(__name__)


def _close_boot_splash() -> None:
    """r639/r641: dismiss the PyInstaller boot splash the moment the real window
    is shown (fills the bar to 100% first). Frozen-only, idempotent - every
    reveal path calls it."""
    with contextlib.suppress(Exception):
        from puripuly_heart import boot_splash
        boot_splash.close()


async def _fade_window_in(page) -> None:
    """r641: fade the main window from transparent to opaque over ~200 ms for a
    soft hand-off from the splash instead of a hard pop. If the platform
    ignores window opacity the window simply appears at full opacity - no worse
    than before. Assumes opacity was set to 0 before the window was shown."""
    for _op in (0.15, 0.35, 0.6, 0.85, 1.0):
        with contextlib.suppress(Exception):
            page.window.opacity = _op
            page.update()
        await asyncio.sleep(0.035)
    with contextlib.suppress(Exception):
        if page.window.opacity != 1.0:
            page.window.opacity = 1.0
            page.update()


DEFAULT_WINDOW_WIDTH = 860
DEFAULT_WINDOW_HEIGHT = 680
MIN_WINDOW_WIDTH = 720
MIN_WINDOW_HEIGHT = 560
APP_CONTENT_PADDING = 16
DEBUG_PREVIEW_TALK_TOGETHER_PASS_ID = "7KQ9M2"


def _callable_accepts_keyword(callable_obj: object, keyword: str) -> bool:
    try:
        parameters = inspect.signature(callable_obj).parameters
    except (TypeError, ValueError):
        return True
    return keyword in parameters or any(
        parameter.kind == inspect.Parameter.VAR_KEYWORD for parameter in parameters.values()
    )


def _write_discord_callback_preview_page(locale: str | None) -> str:
    html = render_discord_oauth_callback_completion_page(locale)
    with tempfile.NamedTemporaryFile(
        "wb",
        prefix="puripuly-discord-callback-",
        suffix=".html",
        delete=False,
    ) as handle:
        handle.write(html)
        path = Path(handle.name)
    return path.as_uri()


class TranslatorApp:
    def __init__(self, page: ft.Page, *, config_path, debug_ui_preview: bool = False):
        self.page = page
        self.controller = GuiController(
            page=page,
            app=self,
            config_path=config_path,
        )
        self.overlay_state = "off"
        self.overlay_failure_reason: str | None = None
        self.overlay_peer_contract = None
        self.debug_ui_preview = bool(debug_ui_preview)
        self.debug_preview_panel: DebugPreviewPanel | None = None
        self._openrouter_pkce_request_active = False
        self._discord_managed_auth_generation = 0
        self._discord_managed_auth_cancelled = False
        self._discord_managed_auth_task_handle = None
        self._launch_high_priority_feedback_shown = False
        self._launch_high_priority_feedback_reason: str | None = None
        self._launch_high_priority_snackbar = None
        self._microphone_test_dialog: MicrophoneTestDialog | None = None
        self._setup_page()
        self._build_layout()

        # Link Dashboard callbacks
        self.view_dashboard.on_send_message = self._on_manual_submit
        # r352: naming a line the recogniser could not place.
        self.view_dashboard.on_enroll_speaker_voiceprint = (
            lambda embedding, name: self.controller.enroll_speaker_voiceprint(
                embedding, name
            )
        )
        self.view_dashboard.on_enroll_speaker = (
            lambda cluster_id, name: self.controller.enroll_speaker(cluster_id, name)
        )
        self.view_dashboard.on_speaker_name_lookup = (
            lambda cluster_id: self.controller.speaker_name_for_cluster(cluster_id)
        )
        # r338: renaming a known voice is a rename of the PERSON — every
        # session cluster of theirs follows, so the whole log relabels.
        self.view_dashboard.on_rename_speaker = (
            lambda old, new: self.controller.rename_speaker(old, new)
        )
        self.view_dashboard.on_speaker_clusters_for_name = (
            lambda name: self.controller.speaker_clusters_for_name(name)
        )
        # r341: the dialog previews a merge before it happens, and "only this
        # speaker" corrects a misidentified line without touching the person.
        self.view_dashboard.on_speaker_variant_count = (
            lambda name: self.controller.speaker_variant_count(name)
        )
        self.view_dashboard.on_detach_speaker_cluster = (
            lambda cluster_id: self.controller.detach_speaker_cluster(cluster_id)
        )
        # r332: version-label menu actions.
        self.view_dashboard.on_check_updates = self._title_menu_check_updates
        self.view_dashboard.on_show_changelog = self._title_menu_show_changelog
        self.view_dashboard.on_toggle_translation = self._on_translation_toggle
        self.view_dashboard.on_toggle_stt = self._on_stt_toggle
        self.view_dashboard.on_toggle_overlay = self._on_overlay_toggle
        self.view_dashboard.on_toggle_peer_translation = self._on_peer_translation_toggle
        self.view_dashboard.on_language_change = self._on_language_change
        self.view_dashboard.on_filter_peer_by_target_languages_change = self._on_filter_peer_change
        self.view_dashboard.on_translator_change = self._on_translator_change
        self.view_dashboard.on_transliteration_change = self._on_transliteration_change
        self.view_dashboard.on_pinyin_word_grouping_change = self._on_pinyin_word_grouping_change
        self.view_dashboard.on_auto_detect_voice_change = self._on_auto_detect_voice_change
        self.view_dashboard.on_separate_text_translation_change = self._on_separate_text_translation_change
        self.view_dashboard.on_separate_target_pref_change = self._on_separate_target_pref_change
        self.view_dashboard.on_chatbox_format_change = self._on_chatbox_format_change
        self.view_dashboard.on_chat_log_format_change = self._on_chat_log_format_change
        self.view_dashboard.on_chat_reading_flag_change = self._on_chat_reading_flag_change
        self.view_dashboard.on_auto_detect_ignore_own_change = self._on_auto_detect_ignore_own_change
        self.view_dashboard.on_ignore_fillers_change = self._on_ignore_fillers_change
        self.view_dashboard.on_speaker_in_room = self._speaker_in_room
        self.view_dashboard.on_peer_source_click = self._on_peer_source_click
        self.view_dashboard.on_get_speaker_policy = (
            lambda name: self.controller.speaker_voice_policy(name))
        self.view_dashboard.on_set_speaker_policy = (
            lambda name, muted=None, language=None:
                self.controller.set_speaker_voice_policy(
                    name, muted=muted, language=language))
        self._peer_source_options_cache = None
        self._peer_source_last_available = True     # r635: see _relabel_peer_source_display
        with contextlib.suppress(Exception):
            self._sync_peer_source_display()
        with contextlib.suppress(Exception):
            self._refresh_peer_source_options_async()
        self.view_dashboard.on_request_current_translator = self._current_translator_model_value
        self.view_dashboard.on_request_deepl_usage_refresh = self._on_request_deepl_usage_refresh
        self.view_dashboard.on_toggle_floating_chat = self._toggle_floating_chat
        from puripuly_heart.ui.avatar_controls import AvatarControls

        self.avatar_controls = AvatarControls(
            get_state=self._avatar_state,
            apply=self._apply_avatar_state,
            send=self._send_avatar_parameter,
        )
        self._avatar_sync_task = None
        self.view_dashboard.floating_chat_open = self._floating_chat_is_open
        with contextlib.suppress(Exception):
            from puripuly_heart.providers.llm.openai_chat import USAGE as _OPENAI_USAGE

            _OPENAI_USAGE.add_listener(self._on_openai_usage)
        self.view_dashboard.on_request_stt_download = self._on_request_stt_download
        self.view_dashboard.on_stt_provider_change = self._on_dashboard_stt_provider_change
        self.view_dashboard.on_peer_stt_provider_change = self._on_dashboard_peer_stt_provider_change
        self.view_dashboard.on_open_settings_page = self._open_settings_tab
        # (Prototype) OCR detection overlay — self-contained, off by default.
        from puripuly_heart.ocr.manager import OcrOverlayManager
        self._ocr_manager = OcrOverlayManager()
        self.view_dashboard.on_toggle_ocr = self._on_toggle_ocr
        self.view_dashboard.on_ocr_remove_module = self._on_ocr_remove_module
        self.view_dashboard.on_ocr_paste_reader = self._ocr_manager.ensure_paste_reader
        self.view_dashboard.on_ocr_prewarm_change = self._ocr_manager.set_prewarm
        self.view_dashboard.on_ocr_region_toggle = self._ocr_manager.toggle_region
        self.view_dashboard.on_ocr_region_state = self._ocr_manager.region_enabled
        self.view_dashboard.on_ocr_region_set = self._ocr_manager.select_region
        self.view_dashboard.on_ocr_bubbles_change = self._ocr_manager.set_bubbles_only
        self.view_dashboard.on_ocr_scope_change = self._ocr_manager.set_vrchat_only
        self.view_dashboard.on_ocr_window_change = self._ocr_manager.set_window_title
        self.view_dashboard.on_ocr_window_list = self._ocr_manager.list_windows
        self.view_dashboard.on_ocr_xlat_service_change = self._ocr_manager.set_xlat_service
        self.view_dashboard.on_ocr_style_change = self._ocr_manager.set_style
        self.view_dashboard.on_ocr_foreign_change = self._ocr_manager.set_foreign_only
        self.view_dashboard.on_ocr_ignore_names_change = self._ocr_manager.set_ignore_names
        self.view_dashboard.on_ocr_ignore_pronouns_change = self._ocr_manager.set_ignore_pronouns
        self.view_dashboard.on_ocr_translate_change = self._ocr_manager.set_translate
        self.view_dashboard.on_overlay_lock_change = self._on_dashboard_overlay_lock_change
        self.view_dashboard.on_overlay_transparency_change = self._on_overlay_transparency_change
        # r362/r363: caption appearance from the overlay's right-click menu.
        self.view_dashboard.on_overlay_edge_style_change = self._on_overlay_edge_style_change
        self.view_dashboard.on_overlay_text_background_change = (
            self._on_overlay_text_background_change
        )
        self.view_dashboard.on_chatbox_send_peer_toggle = self._on_dashboard_chatbox_send_peer_toggle
        self.view_dashboard.on_loopback_mode_change = self._on_dashboard_loopback_mode_change
        self.view_dashboard.on_loopback_translation_only_change = (
            self._on_dashboard_loopback_translation_only_change
        )
        self.view_dashboard.on_self_in_overlay_toggle = self._on_dashboard_self_in_overlay_toggle
        self.view_dashboard.on_overlay_peer_preview_toggle = (
            self._on_dashboard_peer_preview_toggle
        )
        self.view_dashboard.on_typed_in_overlay_toggle = self._on_dashboard_typed_in_overlay_toggle
        self.view_dashboard.on_vrc_mute_sync_toggle = self._on_dashboard_vrc_mute_sync_toggle
        self.view_dashboard.on_overlay_mode_select = self._on_dashboard_overlay_mode_select
        self.view_dashboard.on_overlay_single_turn_change = self._on_dashboard_overlay_single_turn_change
        self.view_dashboard.on_overlay_display_toggle = self._on_dashboard_overlay_display_toggle
        self.view_dashboard.on_overlay_size_select = self._on_dashboard_overlay_size_change

        self.view_settings.on_settings_changed = self._on_settings_changed
        self.view_settings.on_prompt_apply_settings = self._on_prompt_apply_settings
        self.view_settings.on_providers_changed = self._on_providers_changed
        self.view_settings.on_request_openrouter_pkce = self._on_request_openrouter_pkce
        self.view_settings.on_verify_api_key = self._on_verify_api_key
        self.view_settings.on_secret_cleared = self._on_secret_cleared
        self.view_settings.on_local_llm_secret_changed = self._on_local_llm_secret_changed
        self.view_settings.on_start_microphone_test = self._on_start_microphone_test
        # r338: Saved voices manager — rename/remove enrolled people without
        # waiting for them to speak again.
        self.view_settings.on_list_saved_voices = (
            lambda: self.controller.enrolled_speakers()
        )
        # r349: an empty list after the voice-model upgrade needs explaining.
        self.view_settings.on_saved_voices_reset_reason = (
            lambda: self.controller.saved_voices_reset_reason()
        )
        self.view_settings.on_rename_saved_voice = self._on_rename_saved_voice
        self.view_settings.on_forget_saved_voice = self._on_forget_saved_voice
        # r345: the naming dialog links straight into the manager.
        self.view_dashboard.on_open_voice_manager = (
            lambda: self.view_settings._on_saved_voices_click(page=self.page)
        )
        # r341: destructive voice edits are snapshotted; the manager can put
        # the previous state back, and warns before a merge.
        self.view_settings.on_voice_name_taken = (
            lambda name: self.controller.speaker_name_taken(name)
        )
        self.view_settings.on_can_undo_voice_edit = (
            lambda: self.controller.can_undo_speaker_edit()
        )
        self.view_settings.on_undo_voice_edit = (
            lambda: self.controller.undo_speaker_edit()
        )
        self.view_settings.on_desktop_overlay_lock_change = self._on_desktop_overlay_lock_change
        self.view_settings.on_desktop_overlay_size_change = self._on_desktop_overlay_size_change
        self.view_settings.on_desktop_overlay_recovery_action = (
            self._on_desktop_overlay_recovery_action
        )
        self.view_settings.on_desktop_overlay_position_reset = (
            self._on_desktop_overlay_position_reset
        )
        self.view_settings.on_view_logs = self._open_logs_tab
        self.view_settings.show_snackbar = self._show_snackbar
        self.view_logs.on_mode_change = self._on_runtime_logging_mode_change
        self.view_logs.set_runtime_logging_mode(self.controller.runtime_logging_mode)
        self.view_api_requests.on_send_custom_request = self._on_send_custom_api_request
        runtime_log_basic = getattr(self.controller, "log_basic", None)
        runtime_log_detailed = getattr(self.controller, "log_detailed", None)
        if callable(runtime_log_basic):
            self.view_settings.runtime_log_basic = runtime_log_basic
        if callable(runtime_log_detailed):
            self.view_settings.runtime_log_detailed = runtime_log_detailed
        self.view_dashboard.runtime_log_detailed = self._log_detailed

        calibration_begin = getattr(self.controller, "begin_overlay_calibration", None)
        calibration_change = getattr(self.controller, "set_overlay_calibration_field", None)
        calibration_apply = getattr(self.controller, "apply_overlay_calibration", None)
        calibration_cancel = getattr(self.controller, "cancel_overlay_calibration", None)
        if callable(calibration_begin):
            self.view_settings.on_overlay_calibration_begin = calibration_begin
            self.view_settings.on_module_action = self._on_module_action
        if callable(calibration_change):
            self.view_settings.on_overlay_calibration_change = calibration_change
        if callable(calibration_apply):
            self.view_settings.on_overlay_calibration_apply = calibration_apply
        if callable(calibration_cancel):
            self.view_settings.on_overlay_calibration_cancel = calibration_cancel

        set_overlay_calibration = getattr(self.view_settings, "set_overlay_calibration", None)
        overlay_calibration = getattr(self.controller, "overlay_calibration", None)
        if callable(set_overlay_calibration) and overlay_calibration is not None:
            set_overlay_calibration(overlay_calibration)

    def _setup_page(self):
        self.page.title = t("app.title")
        self.page.theme_mode = ft.ThemeMode.DARK
        register_fonts(self.page)
        self.page.theme = get_app_theme(font_family=font_for_language(get_locale()))
        self.page.bgcolor = "#2e2f32"
        self.page.padding = 0
        self.page.window.frameless = False
        self.page.window.resizable = True
        self.page.window.width = DEFAULT_WINDOW_WIDTH
        self.page.window.height = DEFAULT_WINDOW_HEIGHT
        self.page.window.min_width = MIN_WINDOW_WIDTH
        self.page.window.min_height = MIN_WINDOW_HEIGHT
        self.page.window.icon = "icons/icon.ico"
        self.page.on_keyboard_event = self._on_keyboard_event
        # r635: Flet 0.28 fires page.on_resized (on_resize never existed), so
        # window size persistence had been dead since the handler was added
        self.page.on_resized = self._on_page_resized

        async def _reveal_backstop() -> None:
            # safety net for the hidden start: if startup dies before the
            # normal reveal, never leave the window invisible
            await asyncio.sleep(8)
            with contextlib.suppress(Exception):
                from puripuly_heart import boot_stealth as _bs
                _bs.finish()
            with contextlib.suppress(Exception):
                self.page.window.opacity = 1.0   # r641: clear any early fade
            self.page.window.visible = True
            with contextlib.suppress(Exception):
                self.page.update()
            _close_boot_splash()  # r639: never leave the splash stuck

        with contextlib.suppress(Exception):
            self.page.run_task(_reveal_backstop)

    def _build_layout(self):
        self.view_dashboard = DashboardView()
        self.view_settings = SettingsView()
        self.view_logs = LogsView()
        from puripuly_heart.ui.views.api_requests import ApiRequestsView

        self.view_api_requests = ApiRequestsView()
        self.view_about = AboutView()
        self.view_settings.set_overlay_runtime_state(self.overlay_state)

        self._nav_selected = 0
        # Wire dashboard sidebar nav → app navigation
        self.view_dashboard.on_nav_change = self._on_nav_change
        self._wire_update_flow()

        # beta/steam-bridge: translate Steam messages with the app's own
        # configured translator + the user's source/target languages.
        with contextlib.suppress(Exception):
            _sv = getattr(self.view_dashboard, "_steam_view", None)
            if _sv is not None:
                from uuid import uuid4 as _uuid4

                async def _steam_translate(text: str, to_them: bool) -> str:
                    # Use the Steam tab's own picked languages (defaults seeded
                    # from the app settings) so it works with the sidebar hidden.
                    mine = getattr(_sv, "_src_lang", None) or "en"
                    theirs = getattr(_sv, "_tgt_lang", None) or "zh-CN"
                    src, tgt = (mine, theirs) if to_them else (theirs, mine)
                    mv = getattr(_sv, "_tr_provider", "") or ""
                    cur = ""
                    with contextlib.suppress(Exception):
                        cur = self.controller.settings.translation.model.value
                    llm = None
                    if mv and mv != cur:
                        # Steam-tab override: build (and cache) that model directly
                        with contextlib.suppress(Exception):
                            llm = _steam_provider_for(mv)
                    if llm is None:
                        llm = getattr(self.controller.hub, "llm", None)
                    if llm is None:
                        from puripuly_heart.providers.llm.free_web import (
                            FreeWebTranslationProvider,
                        )
                        llm = FreeWebTranslationProvider("bing")
                    res = await llm.translate(
                        utterance_id=_uuid4(), text=text, system_prompt="",
                        source_language=src, target_language=tgt, context="")
                    return getattr(res, "text", text) or text

                _sv.translate_message = _steam_translate
                _sv.on_open_app_settings = self._open_settings_tab

                # ── Steam-tab translator picker: the same SettingsModal card
                # system as the dashboard, plain model names, greyed only when a
                # personal API key is required and missing. A picked model is
                # built directly (settings clone, same pattern as the OCR
                # bridge) so any non-greyed card genuinely works.
                from puripuly_heart.config.settings import TranslationModel as _STM
                _STR_LABELS = {
                    _STM.GEMMA4: "Gemma 4 26B",
                    _STM.DEEPSEEK_V4_FLASH: "DeepSeek V4 Flash",
                    _STM.DEEPSEEK_V4_PRO: "DeepSeek V4 Pro",
                    _STM.GPT_6_LUNA: "GPT-6 Luna",
                    _STM.GPT_61_SOL: "GPT-6.1 Sol",
                    _STM.GEMINI_3_FLASH: "Gemini 3.8 Flash",
                    _STM.GEMINI_31_FLASH_LITE: "Gemini 3.5 Flash-Lite",
                    _STM.QWEN_35_PLUS: "Qwen 3.5 Plus",
                    _STM.DEEPL: "DeepL",
                    _STM.INDEX_TRANSLATE: "Index-Translate 35B A3B",
                    _STM.GOOGLE_TRANSLATE: "Google Translate",
                    _STM.BING: "Bing",
                    _STM.PAPAGO: "Papago",
                    _STM.LOCAL_LLM: "Local LLMs",
                }
                _STR_NEEDS_KEY = {_STM.DEEPSEEK_V4_PRO, _STM.GPT_6_LUNA,
                                  _STM.GPT_61_SOL, _STM.GEMINI_3_FLASH,
                                  _STM.GEMINI_31_FLASH_LITE, _STM.QWEN_35_PLUS,
                                  _STM.DEEPL}
                _steam_tr_cache: dict[str, object] = {}

                def _steam_provider_for(model_value: str):
                    prov = _steam_tr_cache.get(model_value)
                    if prov is not None:
                        return prov
                    import copy as _copy
                    from puripuly_heart.app.wiring import (create_llm_provider,
                                                           create_secret_store)
                    from puripuly_heart.config.settings import (
                        materialize_translation_settings)
                    matched = next((m for m in _STM
                                    if m.value == model_value), None)
                    if matched is None:
                        raise ValueError(f"unknown translator {model_value!r}")
                    settings = _copy.deepcopy(self.controller.settings)
                    settings.translation.model = matched
                    settings = materialize_translation_settings(settings)
                    secrets = create_secret_store(
                        settings.secrets, config_path=self.controller.config_path)
                    prov = create_llm_provider(
                        settings, secrets=secrets,
                        managed_release_service=getattr(
                            self.controller,
                            "_managed_openrouter_release_service", None),
                        managed_delegate_ready=getattr(
                            self.controller, "_on_managed_trial_delegate_ready",
                            None),
                        runtime_logging=None,
                    )
                    _steam_tr_cache[model_value] = prov
                    return prov

                def _steam_tr_current() -> str:
                    mv = getattr(_sv, "_tr_provider", "") or ""
                    if mv:
                        return mv
                    with contextlib.suppress(Exception):
                        return self.controller.settings.translation.model.value
                    return _STM.BING.value

                _sv.translator_label = lambda: _STR_LABELS.get(
                    next((m for m in _STM if m.value == _steam_tr_current()),
                         None),
                    _steam_tr_current())
                _sv.translator_is_paid = lambda: any(
                    m.value == _steam_tr_current() for m in _STR_NEEDS_KEY)
                _sv.translator_value = _steam_tr_current

                def _on_steam_tr_pick(value: str) -> None:
                    _sv._set_tr_provider(value or "")

                def _open_steam_tr_picker() -> None:
                    from puripuly_heart.ui.components.settings import (
                        OptionItem, SettingsModal)
                    from puripuly_heart.ui.i18n import t as _t
                    has_key = getattr(self.view_dashboard,
                                      "_translator_model_has_key", {}) or {}
                    options = []
                    for m in _STR_LABELS:
                        needs = (m in _STR_NEEDS_KEY
                                 and not has_key.get(m.value, False))
                        desc = _t("settings_modal.requires_api_key") if needs else ""
                        options.append(OptionItem(value=m.value,
                                                  label=_STR_LABELS[m],
                                                  description=desc,
                                                  disabled=needs))
                    options.sort(key=lambda o: o.disabled)
                    SettingsModal(_sv.page, _t("dashboard.modal.translator"),
                                  options, _on_steam_tr_pick,
                                  show_description=True).open(_steam_tr_current())

                _sv.open_translator_picker = _open_steam_tr_picker

                def _steam_popout() -> None:
                    import subprocess as _sp
                    import sys as _sys
                    proc = getattr(self, "_steam_popout_proc", None)
                    if proc is not None and proc.poll() is None:
                        # already open — the tab shows where it went
                        _sv._show_state_overlay("popped")
                        return
                    if getattr(_sys, "frozen", False):
                        args = [_sys.executable, "--steam-window"]
                    else:
                        args = [_sys.executable, "-m", "puripuly_heart.main",
                                "--steam-window"]
                    try:
                        self._steam_popout_proc = _sp.Popen(args, close_fds=True)
                    except Exception:
                        return
                    # The tab MOVES to its own window: the main window returns
                    # to Chat, and while the pop-out lives, re-entering the
                    # Steam tab here shows the popped state (no duplicate chat).
                    _sv._popped_out = True
                    with contextlib.suppress(Exception):
                        self.view_dashboard._select_chat_tab("vrc")
                    with contextlib.suppress(Exception):
                        self.view_dashboard._set_steam_tab_hidden(True)

                    async def _watch() -> None:
                        import asyncio as _aio
                        while True:
                            p = getattr(self, "_steam_popout_proc", None)
                            if p is None or p.poll() is not None:
                                break
                            await _aio.sleep(1.0)
                        _sv._popped_out = False
                        with contextlib.suppress(Exception):
                            self.view_dashboard._set_steam_tab_hidden(False)
                        if _sv._state_mode == "popped":
                            _sv._hide_state_overlay()
                            if _sv._active is not None:
                                with contextlib.suppress(Exception):
                                    self.page.run_task(_sv._open, _sv._active)
                            elif _sv._module_on:
                                _sv._show_state_overlay("idle")

                    self.page.run_task(_watch)

                def _steam_popout_restore() -> None:
                    p = getattr(self, "_steam_popout_proc", None)
                    if p is not None and p.poll() is None:
                        with contextlib.suppress(Exception):
                            p.terminate()
                    # the watcher clears the popped state when the process ends

                _sv.on_popout = _steam_popout
                _sv.on_popout_restore = _steam_popout_restore
                # Seed the Steam tab's language pickers from the app settings.
                with contextlib.suppress(Exception):
                    _langs = self.controller.settings.languages
                    _sv.set_languages(getattr(_langs, "source_language", "") or "",
                                      getattr(_langs, "target_language", "") or "")
                # Seed pinyin from the VRChat chat setting UNLESS the Steam tab has
                # its own saved preference (its settings panel is independent).
                with contextlib.suppress(Exception):
                    if not getattr(_sv, "_pinyin_from_prefs", False):
                        _sv._show_pinyin = bool(getattr(self.view_dashboard, "_chat_show_pinyin", True))
                # Pre-warm the Steam helper so the tab has no "late load".
                # r646: prewarm EARLY again (r631 behaviour). r636 deferred it
                # behind the pipeline-settled gate to avoid spawning the browser
                # during the model load, but that made Steam connect several
                # seconds slower - the user noticed. Spawning the hidden browser
                # in parallel with the model load is fine on any modern machine,
                # and the Steam connection is what people wait on.
                with contextlib.suppress(Exception):
                    _sv.prewarm()

        # r519: OCR used to come back OFF after every update. Restore the pill
        # to whatever the user left it on, and start the module to match.
        with contextlib.suppress(Exception):
            _pg = getattr(self, "page", None)
            if getattr(self.view_dashboard, "_ocr_want_on", False) and _pg is not None:

                async def _restore_ocr() -> None:
                    # r635: page task, not a threading.Timer - the pill flip
                    # mutates mounted controls (single-writer rule). The
                    # toggle spawns the OCR process, so it stays off the loop.
                    with contextlib.suppress(Exception):
                        from puripuly_heart.ocr.manager import ocr_engine_available

                        # r636: the same gate as the Steam prewarm, instead of
                        # a fixed 2 s that landed mid model load.
                        await self._await_pipeline_settled()
                        if not ocr_engine_available():
                            # No engine: the toggle only reverts the pill and
                            # opens the module-download dialog (page.overlay
                            # + page.update) - UI work, so keep it ON the loop.
                            self._on_toggle_ocr(True)
                            return
                        ok = await asyncio.to_thread(self._on_toggle_ocr, True)
                        if ok:
                            self.view_dashboard.set_ocr_on(True)

                _pg.run_task(_restore_ocr)

        # Top nav bar for non-dashboard views (back + tab icons)
        _NAV_ICONS = [
            (ft.Icons.SETTINGS, "Settings"),
            (ft.Icons.ARTICLE, "Logs"),
            (ft.Icons.INFO_OUTLINE, "About"),
            (ft.Icons.SWAP_VERT, "API"),  # view index 4 (appended: About stays 3)
        ]
        _ON = "#48a495"
        _OFF = "#6e7175"
        self._top_nav_icons: list[ft.Icon] = []
        top_nav_tabs: list[ft.Control] = []
        _NAV_INDEX_OFFSET = 1  # Dashboard (0) removed from top nav; icons map to views 1,2,3
        for i, (icon_name, _label) in enumerate(_NAV_ICONS):
            app_idx = i + _NAV_INDEX_OFFSET
            ic = ft.Icon(icon_name, size=18, color=_OFF)
            self._top_nav_icons.append(ic)
            top_nav_tabs.append(
                ft.Container(
                    content=ic,
                    width=40,
                    height=36,
                    alignment=ft.alignment.center,
                    border_radius=6,
                    bgcolor=ft.Colors.TRANSPARENT,
                    on_click=lambda _, idx=app_idx: self._on_nav_change(idx),
                )
            )
        # Update controls on the far right of the top nav: a labeled
        # check-for-updates pill that morphs through the whole flow, and a
        # What's-new button that opens the dated changelog. The About page has
        # no update UI anymore — this bar is the one home for it.
        from puripuly_heart.core.updater import is_self_update_supported
        from puripuly_heart.ui.update_flow import dev_fake_update_enabled, get_update_flow

        toolbar_upd_flow = get_update_flow()
        upd_supported = is_self_update_supported() or dev_fake_update_enabled()
        self._hdr_upd_supported = upd_supported
        self._hdr_upd_label = ft.Text(
            t("update.hdr.check"), size=12, color=_ON, weight=ft.FontWeight.W_600
        )
        self._hdr_upd_btn = ft.Container(
            content=self._hdr_upd_label,
            border=ft.border.all(1, "#4a4b4f"),
            border_radius=8,
            padding=ft.padding.symmetric(horizontal=12, vertical=6),
            on_click=self._on_toolbar_update_click,
            disabled=not upd_supported,
            tooltip=t("update.toolbar.tooltip") if upd_supported
            else t("update.toolbar.unpackaged"),
        )
        self._hdr_whatsnew_text = ft.Text(
            t("update.whatsnew"), size=12, color=_OFF, weight=ft.FontWeight.W_600
        )
        self._hdr_whatsnew_btn = ft.Container(
            content=self._hdr_whatsnew_text,
            border=ft.border.all(1, "#4a4b4f"),
            border_radius=8,
            padding=ft.padding.symmetric(horizontal=12, vertical=6),
            on_click=self._open_changelog_dialog,
            tooltip=t("update.whatsnew.tooltip"),
        )
        hdr_whatsnew_btn = self._hdr_whatsnew_btn

        def _hdr_upd_sync() -> None:
            from puripuly_heart.core.updater import current_build_number

            state = toolbar_upd_flow.state
            if state == "available":
                label = t("update.dialog.download_restart")
            elif state == "downloading":
                label = t("update.hdr.downloading",
                          percent=int(toolbar_upd_flow.progress * 100))
            elif state == "checking":
                label = t("update.hdr.checking")
            elif state == "uptodate":
                build = current_build_number()
                label = t("update.hdr.uptodate", tag=f"r{build}" if build else "—")
            elif state == "ready":
                label = t("update.hdr.restart")
            elif state == "restarting":
                label = t("update.hdr.restarting")
            elif state == "error":
                label = t("update.hdr.retry")
            else:
                label = t("update.hdr.check")
            actionable = state in ("available", "ready")
            self._hdr_upd_label.value = label
            self._hdr_upd_btn.border = ft.border.all(1, _ON if actionable else "#4a4b4f")
            self._hdr_upd_btn.bgcolor = "#2e4a45" if actionable else ft.Colors.TRANSPARENT
            self._hdr_upd_btn.disabled = (
                not upd_supported or state in ("checking", "downloading", "restarting")
            )
            with contextlib.suppress(Exception):
                if self._hdr_upd_btn.page:
                    self._hdr_upd_btn.update()

        # Kept for apply_locale so a UI-language switch re-renders the labels.
        self._hdr_upd_sync_fn = _hdr_upd_sync
        toolbar_upd_flow.add_listener(_hdr_upd_sync)
        _hdr_upd_sync()

        self._top_nav_bar = ft.Container(
            content=ft.Row(
                [
                    ft.IconButton(
                        ft.Icons.ARROW_BACK,
                        icon_size=18,
                        icon_color=_OFF,
                        on_click=lambda _: self._on_nav_change(0),
                        style=ft.ButtonStyle(
                            padding=ft.padding.all(6),
                            overlay_color=ft.Colors.TRANSPARENT,
                        ),
                    ),
                    ft.Container(width=8),
                    *top_nav_tabs,
                    ft.Container(expand=True),
                    hdr_whatsnew_btn,
                    ft.Container(width=8),
                    self._hdr_upd_btn,
                    ft.Container(width=4),
                ],
                spacing=2,
                vertical_alignment=ft.CrossAxisAlignment.CENTER,
            ),
            bgcolor="#3a3b3e",
            height=44,
            padding=ft.padding.symmetric(horizontal=8),
            border=ft.border.only(bottom=ft.BorderSide(1, "#3f4044")),
            visible=False,
        )

        # Content area (full width — nav icons live in the dashboard sidebar)
        self._inner_content = ft.Container(expand=True, padding=0, content=self.view_dashboard)
        self.content_area = ft.Container(
            expand=True,
            padding=0,
            content=ft.Column(
                [self._top_nav_bar, self._inner_content],
                spacing=0,
                expand=True,
            ),
        )

        self.layout = ft.Row(
            controls=[self.content_area],
            expand=True,
            spacing=0,
        )

        root_content = ft.Container(content=self.layout, expand=True, padding=0)
        if self.debug_ui_preview:
            self.debug_preview_panel = self._build_debug_preview_panel()
            self.page.add(
                ft.Container(
                    content=ft.Stack(
                        controls=[root_content, self.debug_preview_panel],
                        fit=ft.StackFit.EXPAND,
                        expand=True,
                    ),
                    expand=True,
                    padding=0,
                )
            )
        else:
            self.page.add(root_content)

    def _wire_update_flow(self) -> None:
        """Feed the shared self-update flow into the dashboard sidebar button
        and the top-nav update pill, and route their clicks."""
        # beta/steam-bridge (local only): NEVER self-update. The dev build's tag
        # parses lower than the public release, so the auto-updater was silently
        # downloading the public build and overwriting the beta on launch. A beta
        # build must never touch the network updater.
        try:
            from puripuly_heart.ui.views.dashboard import _BUILD_TAG as _tag
            if "beta" in str(_tag).lower():
                return
        except Exception:
            pass
        from puripuly_heart.core.updater import sweep_leftover_update_files
        from puripuly_heart.ui.update_flow import get_update_flow, should_auto_apply_on_launch

        # Used to run when the About Updates card was built; that card is gone,
        # so clean stale staging/zip leftovers here at startup instead.
        with contextlib.suppress(Exception):
            sweep_leftover_update_files()

        flow = get_update_flow()

        # Once-per-build "new version" announcement marker. Lives next to (not
        # inside) the update staging dir, which gets swept at every startup.
        from puripuly_heart.config.paths import default_settings_path

        _notified_marker = default_settings_path().parent / "update_notified.txt"

        def _auto_download_enabled() -> bool:
            s = getattr(self.controller, "settings", None)
            return bool(getattr(getattr(s, "ui", None), "auto_download_updates", True))

        _auto_download_attempted = {"done": False}

        def _already_notified(build: int) -> bool:
            try:
                return _notified_marker.read_text(encoding="utf-8").strip() == str(build)
            except Exception:
                return False

        def _mark_notified(build: int) -> None:
            with contextlib.suppress(Exception):
                _notified_marker.write_text(str(build), encoding="utf-8")

        def _remote_build_and_tag() -> tuple[int, str]:
            remote = flow.remote
            build = int(getattr(remote, "build", 0) or 0) if remote is not None else 0
            tag = (getattr(remote, "tag", "") or (f"r{build}" if build > 0 else "")) if remote is not None else ""
            return build, tag

        def _open_update_dialog(*, ready: bool) -> None:
            """One-time (per build) what's-new popup with a restart/download
            action. Dismissible; the sidebar button stays armed either way."""
            build, tag = _remote_build_and_tag()
            if build <= 0 or _already_notified(build):
                return
            _mark_notified(build)
            notes = list(getattr(flow.remote, "notes", ()) or ())
            body: list = []
            if notes:
                body.append(
                    ft.Text(t("update.dialog.whats_new"), size=13, weight=ft.FontWeight.W_600)
                )
                for note in notes:
                    body.append(ft.Text(f"•  {note}", size=13))
            else:
                body.append(ft.Text(t("update.dialog.no_notes"), size=13))
            title_text = t(
                "update.dialog.title_ready" if ready else "update.dialog.title_available",
                tag=tag,
            )
            date = str(getattr(flow.remote, "date", "") or "")
            if date:
                title_text = f"{title_text} — {date}"
            # modal=True: a stray click (or right-click) outside must not
            # dismiss it — it shows once per build, so an accidental dismissal
            # loses the notes. "Later" is always one click away.
            dialog = ft.AlertDialog(
                modal=True,
                title=ft.Text(title_text, size=16),
                content=ft.Column(body, tight=True, spacing=6, width=420),
            )

            def _later(_e) -> None:
                with contextlib.suppress(Exception):
                    self.page.close(dialog)

            def _go(_e) -> None:
                with contextlib.suppress(Exception):
                    self.page.close(dialog)
                if ready:
                    _restart_and_close()
                else:
                    flow.auto_initiated = False
                    with contextlib.suppress(Exception):
                        self.page.run_task(flow.download)

            dialog.actions = [
                ft.TextButton(t("update.dialog.later"), on_click=_later),
                ft.TextButton(
                    t("update.dialog.restart_now" if ready else "update.dialog.download_restart"),
                    on_click=_go,
                ),
            ]
            with contextlib.suppress(Exception):
                self.page.open(dialog)

        def _maybe_announce_available() -> None:
            if flow.remote is None or not flow.comparable or flow.last_error:
                return
            _open_update_dialog(ready=False)

        def _maybe_announce_ready() -> None:
            _open_update_dialog(ready=True)

        def _on_flow_notice(kind: str, detail: str) -> None:
            if kind == "download_failed":
                with contextlib.suppress(Exception):
                    self._show_snackbar(
                        t("update.download_failed_snackbar", reason=detail),
                        ft.Colors.RED_400,
                        duration=6000,
                    )

        flow.on_notice = _on_flow_notice

        _app_started_monotonic = time.monotonic()

        def _restart_and_close() -> None:
            if flow.launch_restart():
                window = self.page.window
                try:
                    window.close()
                except Exception:
                    destroy = getattr(window, "destroy", None)
                    if callable(destroy):
                        destroy()

        def _sync() -> None:
            self.view_dashboard.set_update_flow_state(
                flow.state, flow.progress, flow.sidebar_visible(), flow.sidebar_tooltip()
            )
            if flow.state == "available":
                if (
                    _auto_download_enabled()
                    and not flow.last_error
                    and not _auto_download_attempted["done"]
                ):
                    # Default behavior: fetch the update in the background so the
                    # button goes straight to "restart". One attempt per run — a
                    # failure leaves the button for a manual retry.
                    _auto_download_attempted["done"] = True
                    with contextlib.suppress(Exception):
                        self.page.run_task(flow.download_auto)
                elif not _auto_download_enabled():
                    _maybe_announce_available()
            if flow.state == "ready":
                if flow.auto_initiated:
                    # r317: auto-apply at launch. If the auto-download finished
                    # within the launch grace window, restart into the new build
                    # right away — the app auto-restores its session state, so
                    # "launch" simply lands on the newest version. A download
                    # that completes LATER (the 2-hourly re-check found a new
                    # release mid-session) never restarts on its own — it arms
                    # the button and announces, as before.
                    if should_auto_apply_on_launch(
                        time.monotonic() - _app_started_monotonic
                    ):
                        _restart_and_close()
                    else:
                        _maybe_announce_ready()
                else:
                    # User-initiated download: finish the one-click update.
                    _restart_and_close()

        flow.add_listener(_sync)
        _sync()

        def _on_update_click() -> None:
            if flow.state == "available":
                flow.auto_initiated = False
                self.page.run_task(flow.download)
            elif flow.state == "ready":
                _restart_and_close()

        self.view_dashboard.on_update_click = _on_update_click

    def _build_debug_preview_panel(self) -> DebugPreviewPanel:
        return DebugPreviewPanel(
            on_brake_notice=self._preview_brake_notice,
            on_revoked_notice=self._preview_revoked_notice,
            on_pkce_failure=self._preview_pkce_failure,
            on_discord_auth=self._preview_discord_auth,
            on_discord_callback_page=self._preview_discord_callback_page,
            on_peer_translation_eula=self._preview_peer_translation_eula,
            on_local_qwen_hallucination_modal=self._preview_local_qwen_hallucination_modal,
            on_talk_together_pass_invite_progress=(
                self._preview_talk_together_pass_invite_progress
            ),
            on_capture_fault_cycle=self._preview_capture_fault_cycle,
            on_stt_fault_cycle=self._preview_stt_fault_cycle,
            on_audio_fault_clear=self._preview_audio_fault_clear,
        )

    def _mark_launch_high_priority_feedback_shown(
        self,
        reason: str,
        snackbar: object | None = None,
    ) -> None:
        self._launch_high_priority_feedback_shown = True
        self._launch_high_priority_feedback_reason = reason
        if snackbar is not None:
            self._launch_high_priority_snackbar = snackbar

    def _displace_current_snackbar_for_flet_028(self) -> None:
        """Force-dismiss the visible SnackBar on Flet 0.28.x.

        Flet 0.28.3 updates the Python-side ``SnackBar.open`` flag on
        ``page.close(snackbar)`` but the Flutter-side snackbar remains visible
        until its duration expires. Opening another SnackBar first removes the
        current one, so use a transparent 1 ms replacement as a narrow shim.
        """

        open_control = getattr(self.page, "open", None)
        if not callable(open_control):
            return
        dismissor = ft.SnackBar(
            content=ft.Text("", size=0),
            bgcolor=ft.Colors.TRANSPARENT,
            duration=1,
            behavior=ft.SnackBarBehavior.FLOATING,
            margin=ft.margin.only(bottom=90),
            padding=0,
        )
        with contextlib.suppress(Exception):
            open_control(dismissor)

    def _preview_brake_notice(self) -> None:
        self._show_snackbar(t("managed_release.brake"), ft.Colors.ORANGE_700)

    def _preview_revoked_notice(self) -> None:
        self._show_snackbar(t("managed_release.revoked_contact"), ft.Colors.ORANGE_700)

    def _debug_preview_noop(self) -> None:
        return None

    def _preview_pkce_failure(self) -> None:
        self._show_snackbar(t("openrouter.pkce.failed"), ft.Colors.ORANGE_700)

    def _preview_discord_auth(self) -> None:
        self.show_discord_managed_auth_dialog(preview=True)

    def _preview_discord_callback_page(self) -> None:
        webbrowser.open(_write_discord_callback_preview_page(get_locale()))

    def _preview_peer_translation_eula(self) -> None:
        self._show_peer_translation_eula(self._debug_preview_noop)

    def _preview_local_qwen_hallucination_modal(self) -> None:
        self.show_local_qwen_hallucination_dialog()

    def _preview_talk_together_pass_invite_progress(self) -> None:
        set_managed_key_state = getattr(self.view_settings, "set_managed_key_state", None)
        if not callable(set_managed_key_state):
            return
        set_managed_key_state(
            visible=True,
            remaining_percent=100,
            referral_id=DEBUG_PREVIEW_TALK_TOGETHER_PASS_ID,
            remember_referral_id=False,
            pass_status=TalkTogetherPassStatus(
                pass_id=DEBUG_PREVIEW_TALK_TOGETHER_PASS_ID,
                invite_count=1,
                invite_limit=5,
                bonus_translations_per_friend=200,
            ),
        )

    def _preview_capture_fault_cycle(self) -> None:
        profile = self.controller.cycle_debug_capture_fault_profile()
        self._show_snackbar(
            t("debug_preview.capture_fault_snackbar", profile=profile), ft.Colors.ORANGE_700
        )

    def _preview_stt_fault_cycle(self) -> None:
        profile = self.controller.cycle_debug_stt_fault_profile()
        self._show_snackbar(
            t("debug_preview.stt_fault_snackbar", profile=profile), ft.Colors.ORANGE_700
        )

    def _preview_audio_fault_clear(self) -> None:
        self.controller.clear_debug_audio_fault_profiles()
        self._show_snackbar(t("debug_preview.audio_fault_clear"), ft.Colors.GREEN_700)

    def _show_peer_translation_eula(self, on_accept) -> None:
        dialog = PeerTranslationEulaDialog(
            self.page,
            on_accept=on_accept,
            on_cancel=self._debug_preview_noop,
        )
        self._peer_translation_eula_dialog = dialog
        dialog.open()

    def _title_menu_check_updates(self) -> None:
        """Manual check from the version label (r332) — same flow as the
        sidebar button, with a status snackbar either way."""
        from puripuly_heart.ui.update_flow import get_update_flow

        async def _run() -> None:
            flow = get_update_flow()
            await flow.check()
            if flow.state == "available":
                message = flow.sidebar_tooltip() or t("app.update_check.available")
                color = ft.Colors.TEAL_700
            elif flow.last_error:
                message = t("app.update_check.failed").format(reason=flow.last_error)
                color = ft.Colors.RED_400
            else:
                message = t("app.update_check.up_to_date")
                color = ft.Colors.TEAL_700
            with contextlib.suppress(Exception):
                self._show_snackbar(message, color)

        self.page.run_task(_run)

    def _on_forget_saved_voice(self, name: str) -> bool:
        """Delete an enrolled voice AND clear its name from the visible log
        (r345) — rendered lines revert to their anonymous label. The cluster
        list must be captured BEFORE forget(), which clears the session map.
        """
        clusters = self.controller.speaker_clusters_for_name(name)
        ok = bool(self.controller.forget_speaker(name))
        if ok:
            with contextlib.suppress(Exception):
                self.view_dashboard.clear_speaker_name_tags(name, clusters)
        return ok

    def _on_rename_saved_voice(self, old_name: str, new_name: str) -> bool:
        """Rename an enrolled voice from Settings and relabel the chat log.

        r338: the rename has to reach the already-rendered entries too, or the
        log keeps showing the old name until those messages scroll away — the
        exact complaint that started this ("it didnt rename all of the other
        ones ... immediately in the logs").
        """
        ok = bool(self.controller.rename_speaker(old_name, new_name))
        if ok:
            with contextlib.suppress(Exception):
                self.view_dashboard._retro_label_speaker_tags(
                    -1, new_name, also_named=old_name
                )
        return ok

    def _title_menu_show_changelog(self) -> None:
        """r333: open the FULL changelog (every build, newest first), not just
        the newest build's bullets — asked for explicitly: "show the full
        change log like the one in settings".

        r335: open the changelog WINDOW directly. Navigating to the info page
        only got you to the page the button lives on — you still had to find
        and press the button ("pressing change log just opens the info page").
        """
        with contextlib.suppress(Exception):
            self._open_changelog_dialog()

    def show_local_qwen_hallucination_dialog(self) -> None:
        dialog = LocalQwenHallucinationDialog(self.page)
        self._local_qwen_hallucination_dialog = dialog
        dialog.open()

    def _accept_peer_translation_eula_and_enable(self) -> None:
        async def _task():
            settings = getattr(self.controller, "settings", None)
            if settings is not None:
                settings.ui.peer_translation_eula_accepted = True
                config_path = getattr(self.controller, "config_path", None)
                if config_path is not None:
                    save_settings(config_path, settings)
            await self.controller.set_peer_translation_enabled(True)

        self.page.run_task(_task)

    def _close_open_dialog_for_navigation(self) -> None:
        microphone_test_dialog = getattr(self, "_microphone_test_dialog", None)
        if microphone_test_dialog is not None and getattr(
            microphone_test_dialog,
            "is_open",
            False,
        ):
            microphone_test_dialog.close(notify=True)
            return

        dialog = getattr(self.page, "dialog", None)
        close_dialog = getattr(self.page, "close", None)
        if dialog is None or not callable(close_dialog):
            return
        try:
            close_dialog(dialog)
        except Exception:
            logger.exception("Failed to close dialog during navigation")

    def _queue_settings_mutation_task(self, task_factory) -> None:
        queue = getattr(self, "_settings_mutation_queue", None)
        if queue is None:
            queue = []
            self._settings_mutation_queue = queue
        queue.append(task_factory)
        if getattr(self, "_settings_mutation_worker_active", False):
            return
        self._settings_mutation_worker_active = True

        async def _worker():
            try:
                while self._settings_mutation_queue:
                    next_task = self._settings_mutation_queue.pop(0)
                    try:
                        await next_task()
                    except Exception:
                        logger.exception("Settings mutation task failed")
            finally:
                self._settings_mutation_worker_active = False

        self.page.run_task(_worker)

    def _content_padding_for_index(self, index: int) -> int:
        return 0 if index == 0 else APP_CONTENT_PADDING

    def _ui_hop(self, fn, *a) -> bool:
        """Reschedule fn onto the page event loop when called from a worker
        thread (single-writer rule - mirrors DashboardView._ui_hop).
        Returns True when rescheduled."""
        # r635: reads the APP's page, not the dashboard's - Control.page is
        # None while the dashboard is unmounted (Settings/Logs/About showing),
        # so hopping through it was inert for every return-to-dashboard swap.
        pg = getattr(self, "page", None)
        loop = getattr(pg, "loop", None) if pg is not None else None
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

    async def _await_pipeline_settled(self) -> None:
        """r636: hold a non-critical startup warmup until the speech pipeline
        is up, or the controller's gate times out (15 s). Safe to await before
        start() has run - the gate is created lazily."""
        waiter = getattr(self.controller, "await_pipeline_settled", None)
        if not callable(waiter):
            return
        with contextlib.suppress(Exception):
            await waiter()

    def _run_after_pipeline_settled(self, fn) -> None:
        """r636: same gate, for a plain callable. Runs fn inline when there is
        no page loop to defer onto (headless tests)."""
        pg = getattr(self, "page", None)

        async def _later() -> None:
            await self._await_pipeline_settled()
            with contextlib.suppress(Exception):
                fn()

        if pg is not None:
            try:
                pg.run_task(_later)
                return
            except Exception:
                pass
        with contextlib.suppress(Exception):
            fn()

    def _on_nav_change(self, index: int):
        # r635: sync handler = executor thread, but the view swap below
        # mutates mounted trees - hop to the page loop (single-writer rule)
        if self._ui_hop(self._on_nav_change, index):
            return
        # Track previous tab for Settings auto-apply
        previous_tab = getattr(self, "_current_tab", 0)
        if previous_tab != index:
            self._close_open_dialog_for_navigation()
        self._current_tab = index

        # Temporarily lock overlay while Settings is open so it doesn't block clicks
        dash = getattr(self, "view_dashboard", None)
        if index == 1 and previous_tab != 1:
            # Entering settings: remember lock state and lock
            if dash is not None:
                self._settings_tab_overlay_was_locked = getattr(dash, "_overlay_locked", False)
                if not self._settings_tab_overlay_was_locked:
                    try:
                        dash.set_overlay_locked(True)
                        if callable(getattr(dash, "on_overlay_lock_change", None)):
                            dash.on_overlay_lock_change(True)
                    except Exception:
                        pass
        elif previous_tab == 1 and index != 1:
            # Leaving settings: restore lock state
            was_locked = getattr(self, "_settings_tab_overlay_was_locked", None)
            if was_locked is not None and dash is not None:
                try:
                    dash.set_overlay_locked(bool(was_locked))
                    if callable(getattr(dash, "on_overlay_lock_change", None)):
                        dash.on_overlay_lock_change(bool(was_locked))
                except Exception:
                    pass

        # Auto-apply Settings changes when leaving Settings (tab 1)
        if previous_tab == 1 and index != 1:
            if self.view_settings.has_provider_changes:
                pending_settings = self.view_settings.consume_provider_apply_settings()
                if pending_settings is not None:
                    self.view_settings.has_provider_changes = False
                    self._sync_stt_label(pending_settings)
                    try:
                        sync_fn = getattr(self.view_settings, "sync_stt_provider_label", None)
                        if callable(sync_fn) and pending_settings is not None:
                            _prov = getattr(getattr(pending_settings, "provider", None), "stt", None)
                            if _prov is not None:
                                _val = _prov.value if hasattr(_prov, "value") else str(_prov)
                                sync_fn(_val)
                    except Exception:
                        pass

                    async def _task():
                        await self.controller.apply_providers(pending_settings)
                        # the translator may have changed: show/hide its usage
                        with contextlib.suppress(Exception):
                            await self._refresh_deepl_usage_display()

                    self._queue_settings_mutation_task(_task)
            elif getattr(self.view_settings, "has_pending_prompt_changes", False):
                pending_settings = self.view_settings.consume_prompt_apply_settings()
                if pending_settings is not None:

                    async def _task():
                        merged_settings = (
                            self.controller.merge_settings_tab_apply_with_current_languages(
                                pending_settings
                            )
                        )
                        await self.controller.apply_settings(merged_settings)

                    self._queue_settings_mutation_task(_task)

        # This swap disposes the WHOLE dashboard — including the Steam view,
        # which stays mounted in the chat Stack even while the VRC tab is
        # foreground — so the scroll protocol must run whenever the Steam
        # view has ever been mounted, not only when its tab is showing:
        # snapshot before the unmount (teardown scroll events would poison
        # the remembered spot) and re-anchor after the remount (every chat
        # column comes back at the top).
        _sv = getattr(dash, "_steam_view", None) if dash is not None else None
        _steam_live = (_sv is not None
                       and getattr(getattr(dash, "_steam_wrap", None),
                                   "content", None) is not None)
        if _steam_live and previous_tab == 0 and index != 0:
            with contextlib.suppress(Exception):
                _sv.deactivate()
        # r636: the Logs view rebuilt and re-sent its whole text buffer to the
        # client every 200 ms even while another tab was showing (its .page
        # stays set after a swap). Tell it whether it is the visible tab -
        # done BEFORE the swap so the text is already current when the view
        # is serialised back onto the page.
        _logs_on_screen = getattr(getattr(self, "view_logs", None), "set_on_screen", None)
        if callable(_logs_on_screen):
            with contextlib.suppress(Exception):
                _logs_on_screen(index == 2)
        view_map = {0: self.view_dashboard, 1: self.view_settings, 2: self.view_logs,
                    3: self.view_about, 4: self.view_api_requests}
        self._inner_content.content = view_map.get(index, self.view_dashboard)
        self._inner_content.padding = self._content_padding_for_index(index)
        self._top_nav_bar.visible = index != 0
        for i, ic in enumerate(self._top_nav_icons):
            ic.color = "#48a495" if (i + 1) == index else "#6e7175"
        self.content_area.update()
        if _steam_live and index == 0 and previous_tab != 0:
            with contextlib.suppress(Exception):
                _sv.note_remount()
                _sv.activate()
        self._set_bottom_nav_selected(index)
        if index == 1:
            self.view_settings.refresh_prompt_if_empty()
        elif index == 2:
            # Async scroll after rendering completes
            async def _scroll():
                import asyncio

                await asyncio.sleep(0.05)
                await self.view_logs.scroll_to_bottom()

            self.page.run_task(_scroll)
        elif index == 4:
            # Prefill the composer with the ACTIVE formatted prompt (exactly
            # what real requests carry) so the user edits the live prompt —
            # an empty "editable" box with nothing to edit made no sense.
            try:
                hub = getattr(self.controller, "hub", None)
                if hub is not None:
                    prompt = hub._prepare_llm_request_with_mode("", runtime=hub.self_runtime)[0]
                    self.view_api_requests.set_prompt_if_empty(prompt)
            except Exception:
                pass

            async def _scroll_api():
                import asyncio

                await asyncio.sleep(0.05)
                await self.view_api_requests.scroll_to_bottom()

            self.page.run_task(_scroll_api)

    def _open_logs_tab(self) -> None:
        # r635: _on_nav_change hops to the loop and already ends with
        # _set_bottom_nav_selected - a second call here flushed the sidebar
        # from the worker while the loop task was swapping the views.
        self._on_nav_change(2)

    def _open_settings_tab(self) -> None:
        self._on_nav_change(1)

    def _set_bottom_nav_selected(self, index: int) -> None:
        self._nav_selected = index
        with contextlib.suppress(Exception):
            self.view_dashboard.set_sidebar_nav_selected(index)

    def apply_locale(self) -> None:
        self.page.title = t("app.title")
        self.page.theme = get_app_theme(font_family=font_for_language(get_locale()))
        self.view_dashboard.apply_locale()
        with contextlib.suppress(Exception):
            self._relabel_peer_source_display()     # r635
        self.view_settings.apply_locale()
        self.refresh_overlay_peer_contract()
        self.view_logs.apply_locale()
        with contextlib.suppress(Exception):
            self.view_api_requests.apply_locale()
        # Header-bar update controls (built once in _build_layout)
        with contextlib.suppress(Exception):
            self._hdr_whatsnew_text.value = t("update.whatsnew")
            self._hdr_whatsnew_btn.tooltip = t("update.whatsnew.tooltip")
            if self._hdr_upd_supported:
                self._hdr_upd_btn.tooltip = t("update.toolbar.tooltip")
            self._hdr_upd_sync_fn()
            if self._hdr_whatsnew_btn.page:
                self._hdr_whatsnew_btn.update()
        debug_preview_panel = getattr(self, "debug_preview_panel", None)
        apply_debug_locale = getattr(debug_preview_panel, "apply_locale", None)
        if callable(apply_debug_locale):
            apply_debug_locale()
        self.page.update()

    def refresh_overlay_peer_contract(self) -> None:
        controller = getattr(self, "controller", None)
        build_contract = getattr(controller, "build_overlay_peer_consumer_contract", None)
        if not callable(build_contract):
            return
        contract = build_contract()
        self.overlay_peer_contract = contract
        if contract is None:
            return
        view_settings = getattr(self, "view_settings", None)
        set_settings_contract = getattr(view_settings, "set_overlay_peer_contract", None)
        if callable(set_settings_contract):
            set_settings_contract(contract)
        view_dashboard = getattr(self, "view_dashboard", None)
        set_dashboard_contract = getattr(view_dashboard, "set_overlay_peer_contract", None)
        if callable(set_dashboard_contract):
            set_dashboard_contract(contract)

    def _sync_settings_overlay_runtime_state(self) -> None:
        controller = getattr(self, "controller", None)
        settings = getattr(controller, "settings", None)
        overlay_target = None
        if settings is not None:
            overlay_target = getattr(settings.overlay, "target", None)
        # Prefer the actually-active target so the dashboard chip reflects the real
        # mode after SteamVR auto-fallback (e.g. shows PC when SteamVR is off even
        # though the stored preference is VR).
        if controller is not None:
            active_target = getattr(controller, "_active_overlay_target", None)
            if active_target:
                overlay_target = active_target
            else:
                resolve_effective = getattr(
                    controller, "_effective_overlay_target_for_launch", None
                )
                if callable(resolve_effective):
                    try:
                        overlay_target = resolve_effective(settings)
                    except Exception:
                        pass
        # Mirror the VR/Desktop mode onto the dashboard overlay button so users can
        # tell at a glance where captions render (avoids "why is it not showing?").
        # Done before the view_settings early-return so the chip is correct at
        # startup, not only after the first lock/overlay interaction.
        dash = getattr(self, "view_dashboard", None)
        set_mode = getattr(dash, "set_overlay_mode", None)
        if callable(set_mode):
            try:
                set_mode(overlay_target)
            except Exception:
                pass

        view_settings = getattr(self, "view_settings", None)
        set_state = getattr(view_settings, "set_overlay_runtime_state", None)
        if not callable(set_state):
            return
        desktop_locked = False
        if controller is not None:
            desktop_locked = bool(getattr(controller, "desktop_overlay_captions_locked", False))
        set_state(
            self.overlay_state,
            failure_reason=self.overlay_failure_reason,
            overlay_target=overlay_target,
            desktop_captions_locked=desktop_locked,
        )

    def _on_desktop_overlay_lock_change(self, locked: bool) -> None:
        async def _task():
            await self.controller.set_desktop_overlay_captions_locked(bool(locked))
            self._refresh_settings_desktop_overlay_state()

        self.page.run_task(_task)

    def _on_dashboard_overlay_mode_select(self, mode: str) -> None:
        import copy as _copy
        from puripuly_heart.config.settings import (
            OVERLAY_TARGET_DESKTOP,
            OVERLAY_TARGET_STEAMVR,
        )

        mode = str(mode).lower()
        live = getattr(self.controller, "settings", None)
        if live is None:
            return
        try:
            next_settings = _copy.deepcopy(live)
            overlay = next_settings.overlay
            if mode == "auto":
                overlay.auto_switch = True
            else:
                overlay.auto_switch = False
                overlay.target = (
                    OVERLAY_TARGET_DESKTOP
                    if mode == OVERLAY_TARGET_DESKTOP
                    else OVERLAY_TARGET_STEAMVR
                )
        except Exception:
            return
        # Keep the settings view's draft in sync so it can't overwrite this choice.
        try:
            sv = getattr(self, "view_settings", None)
            sv_settings = getattr(sv, "_settings", None)
            if sv_settings is not None and getattr(sv_settings, "overlay", None):
                sv_settings.overlay.auto_switch = next_settings.overlay.auto_switch
                sv_settings.overlay.target = next_settings.overlay.target
                if callable(getattr(sv, "_sync_overlay_controls", None)):
                    sv._sync_overlay_controls()
        except Exception:
            pass
        self._on_settings_changed(next_settings)

    def _on_dashboard_overlay_display_toggle(self, field: str, value: bool) -> None:
        import copy as _copy

        if field not in {
            "show_peer_original",
            "show_translation",
            "show_romanization",
            "show_pinyin",
            "show_romaji",
            "show_romaja",
            "show_latin",
        }:
            return
        live = getattr(self.controller, "settings", None)
        if live is None:
            return
        try:
            next_settings = _copy.deepcopy(live)
            setattr(next_settings.overlay, field, bool(value))
            if field == "show_peer_original":
                # Explicitly touching "orig" opts out of mirroring General's chatbox
                # format — from here on this device keeps its own explicit choice.
                next_settings.overlay.peer_original_follows_chatbox_format = False
        except Exception:
            return
        try:
            sv = getattr(self, "view_settings", None)
            sv_settings = getattr(sv, "_settings", None)
            if sv_settings is not None and getattr(sv_settings, "overlay", None):
                setattr(sv_settings.overlay, field, bool(value))
                if field == "show_peer_original":
                    sv_settings.overlay.peer_original_follows_chatbox_format = False
        except Exception:
            pass
        self._on_settings_changed(next_settings)

    def _on_dashboard_overlay_single_turn_change(self, value: bool) -> None:
        import copy as _copy

        live = getattr(self.controller, "settings", None)
        if live is None:
            return
        try:
            next_settings = _copy.deepcopy(live)
            next_settings.overlay.single_turn_mode = bool(value)
        except Exception:
            return
        try:
            sv = getattr(self, "view_settings", None)
            sv_settings = getattr(sv, "_settings", None)
            if sv_settings is not None and getattr(sv_settings, "overlay", None):
                sv_settings.overlay.single_turn_mode = bool(value)
        except Exception:
            pass
        self._on_settings_changed(next_settings)

    def _on_dashboard_overlay_lock_change(self, locked: bool) -> None:
        self._on_desktop_overlay_lock_change(locked)
        # Mirror locked state back to settings view button
        try:
            self.view_settings.set_desktop_captions_locked(locked)
        except Exception:
            pass

    def _on_dashboard_chatbox_send_peer_toggle(self, value: bool) -> None:
        _s = getattr(self.controller, "settings", None)
        if _s and getattr(_s, "ui", None):
            _s.ui.chatbox_send_peer = value
            try:
                from puripuly_heart.config.settings import save_settings
                save_settings(self.controller.config_path, _s)
            except Exception:
                pass
        # Keep settings view's internal draft in sync so it can't overwrite this toggle
        try:
            _sv_s = getattr(getattr(self, "view_settings", None), "_settings", None)
            if _sv_s and getattr(_sv_s, "ui", None):
                _sv_s.ui.chatbox_send_peer = value
        except Exception:
            pass
        if self.controller and self.controller.hub:
            self.controller.hub.chatbox_send_peer = value
        try:
            from puripuly_heart.ui.i18n import t
            self.view_settings._chatbox_send_peer_text.content.value = t(
                "settings.option.on" if value else "settings.option.off"
            )
            if self.view_settings.page:
                self.view_settings._chatbox_send_peer_text.update()
        except Exception:
            pass

    def _on_dashboard_loopback_mode_change(self, selected_only: bool) -> None:
        _s = getattr(self.controller, "settings", None)
        if _s and getattr(_s, "ui", None):
            _s.ui.loopback_selected_languages_only = selected_only
            try:
                from puripuly_heart.config.settings import save_settings
                save_settings(self.controller.config_path, _s)
            except Exception:
                pass
        try:
            _sv_s = getattr(getattr(self, "view_settings", None), "_settings", None)
            if _sv_s and getattr(_sv_s, "ui", None):
                _sv_s.ui.loopback_selected_languages_only = selected_only
        except Exception:
            pass
        if self.controller and self.controller.hub:
            self.controller.hub.loopback_selected_languages_only = selected_only

    def _on_dashboard_loopback_translation_only_change(self, translation_only: bool) -> None:
        _s = getattr(self.controller, "settings", None)
        if _s and getattr(_s, "ui", None):
            _s.ui.chatbox_send_peer_translation_only = translation_only
            try:
                from puripuly_heart.config.settings import save_settings
                save_settings(self.controller.config_path, _s)
            except Exception:
                pass
        try:
            _sv_s = getattr(getattr(self, "view_settings", None), "_settings", None)
            if _sv_s and getattr(_sv_s, "ui", None):
                _sv_s.ui.chatbox_send_peer_translation_only = translation_only
        except Exception:
            pass
        if self.controller and self.controller.hub:
            self.controller.hub.chatbox_send_peer_translation_only = translation_only

    def _refresh_overlay_self_gate(self) -> None:
        """Push the presenter's coarse self gate after a dashboard toggle.

        r384: neither toggle told the running presenter anything, so a correct
        value sat unused until the next full settings apply — which, for the
        session in which the user flipped the switch, meant never.
        """
        _s = getattr(self.controller, "settings", None)
        presenter = getattr(self.controller, "_overlay_presenter", None)
        if _s is None or presenter is None or self.page is None:
            return
        from puripuly_heart.config.settings import (
            effective_overlay_show_self,
            effective_show_peer_original,
        )
        show_self = effective_overlay_show_self(_s)
        show_translation = bool(_s.overlay.show_translation)
        show_peer_original = effective_show_peer_original(_s)

        async def _task() -> None:
            try:
                await presenter.update_display_preferences(
                    show_translation=show_translation,
                    show_peer_original=show_peer_original,
                    show_self=show_self,
                )
            except Exception:
                pass

        self.page.run_task(_task)

    def _on_dashboard_self_in_overlay_toggle(self, value: bool) -> None:
        _s = getattr(self.controller, "settings", None)
        if _s and getattr(_s, "ui", None):
            _s.ui.self_in_overlay = value
            # r384: write BOTH stores, as the Settings card has since r334.
            # This handler wrote only the hub flag, so switching my own voice
            # back on left overlay.show_self False — and the load-time
            # reconcile ANDs the pair, quietly undoing the change at restart.
            if getattr(_s, "overlay", None) is not None:
                _s.overlay.show_self = value
            try:
                from puripuly_heart.config.settings import save_settings
                save_settings(self.controller.config_path, _s)
            except Exception:
                pass
        if self.controller and self.controller.hub:
            self.controller.hub.self_in_overlay = value
        self._refresh_overlay_self_gate()

    def _on_dashboard_peer_preview_toggle(self, value: bool) -> None:
        """Overlay menu: translate the other person while they still talk."""
        import copy

        async def _task():
            settings = self.controller.settings
            if settings is None:
                return
            updated = copy.deepcopy(settings)
            updated.overlay.peer_live_preview = bool(value)
            await self.controller.apply_settings(updated)
            # keep the Settings page card in step if it is already built
            with contextlib.suppress(Exception):
                view = getattr(self, "view_settings", None)
                if getattr(view, "_settings", None) is not None:
                    view._settings.overlay.peer_live_preview = bool(value)
                    view._sync_overlay_controls()

        self._queue_settings_mutation_task(_task)

    def _on_dashboard_typed_in_overlay_toggle(self, value: bool) -> None:
        _s = getattr(self.controller, "settings", None)
        if _s and getattr(_s, "ui", None):
            _s.ui.typed_in_overlay = value
            try:
                from puripuly_heart.config.settings import save_settings
                save_settings(self.controller.config_path, _s)
            except Exception:
                pass
        if self.controller and self.controller.hub:
            self.controller.hub.typed_in_overlay = value
        self._refresh_overlay_self_gate()

    def _on_vrc_mute_osc_state_changed(self, muted: bool | None) -> None:
        """Callback from VrcMicState when VRChat sends a mute state update via OSC."""
        try:
            dash = getattr(self, "view_dashboard", None)
            if dash is not None and callable(getattr(dash, "set_vrc_mute_sync_osc_state", None)):
                dash.set_vrc_mute_sync_osc_state(muted)
        except Exception:
            pass

    def _on_dashboard_vrc_mute_sync_toggle(self, value: bool) -> None:
        _s = getattr(self.controller, "settings", None)
        if _s and getattr(_s, "osc", None):
            _s.osc.vrc_mic_intercept = value
            try:
                from puripuly_heart.config.settings import save_settings
                save_settings(self.controller.config_path, _s)
            except Exception:
                pass
        # Keep settings view's internal draft in sync so it can't overwrite this toggle
        try:
            _sv_s = getattr(getattr(self, "view_settings", None), "_settings", None)
            if _sv_s and getattr(_sv_s, "osc", None):
                _sv_s.osc.vrc_mic_intercept = value
        except Exception:
            pass

        async def _task():
            await self.controller._configure_vrc_mic_receiver(enabled=value)

        self.page.run_task(_task)

    def _on_overlay_transparency_change(self, alpha: float) -> None:
        async def _task():
            await self.controller.set_desktop_overlay_background_alpha(float(alpha))
            self._refresh_settings_desktop_overlay_state()

        self.page.run_task(_task)

    def _on_overlay_edge_style_change(self, style: str) -> None:
        async def _task():
            await self.controller.set_desktop_overlay_edge_style(str(style))
            self._refresh_settings_desktop_overlay_state()

        self.page.run_task(_task)

    def _on_overlay_text_background_change(self, alpha: float) -> None:
        async def _task():
            await self.controller.set_desktop_overlay_text_background_alpha(float(alpha))
            self._refresh_settings_desktop_overlay_state()

        self.page.run_task(_task)

    def _on_desktop_overlay_size_change(self, size_preset: str) -> None:
        async def _task():
            await self.controller.set_desktop_overlay_size_preset(size_preset)
            self._refresh_settings_desktop_overlay_state()

        self.page.run_task(_task)

    def _on_dashboard_overlay_size_change(self, size_preset: str) -> None:
        # Dashboard right-click "Size" submenu — same path as the Settings size
        # control so the two stay in sync (the controller persists the preset and
        # live-resizes the overlay; _refresh pushes the new value back to both views).
        async def _task():
            await self.controller.set_desktop_overlay_size_preset(size_preset)
            self._refresh_settings_desktop_overlay_state()

        self.page.run_task(_task)

    def _on_desktop_overlay_recovery_action(self, action: str) -> None:
        if action not in {"retry", "reopen"}:
            return

        async def _task():
            await self.controller.set_overlay_enabled(True)

        self.page.run_task(_task)

    def _on_desktop_overlay_position_reset(self) -> None:
        async def _task():
            await self.controller.reset_desktop_overlay_position()
            self._refresh_settings_desktop_overlay_state()

        self.page.run_task(_task)

    def _refresh_settings_desktop_overlay_state(self) -> None:
        controller = getattr(self, "controller", None)
        settings = getattr(controller, "settings", None)
        view_settings = getattr(self, "view_settings", None)
        sync_settings = getattr(view_settings, "sync_desktop_overlay_settings", None)
        if settings is not None and callable(sync_settings):
            sync_settings(settings)
        self._sync_settings_overlay_runtime_state()
        # Sync lock button + size submenu on dashboard
        try:
            locked = bool(getattr(controller, "desktop_overlay_captions_locked", False))
            dash = getattr(self, "view_dashboard", None)
            if dash is not None:
                set_locked = getattr(dash, "set_overlay_locked", None)
                if callable(set_locked):
                    set_locked(locked)
                set_size = getattr(dash, "set_overlay_size_preset", None)
                if callable(set_size) and settings is not None:
                    try:
                        preset = settings.overlay.desktop_flet.size_preset
                    except Exception:
                        preset = None
                    if preset:
                        set_size(preset)
        except Exception:
            pass

    def on_desktop_overlay_state_changed(
        self,
        *,
        interaction_mode: str | None = None,
        captions_locked: bool | None = None,
    ) -> None:
        # Mirror the overlay's own lock toggle (clicked from the in-overlay lock icon)
        # back onto the dashboard + settings lock controls so they stay in sync.
        if captions_locked is not None:
            dash = getattr(self, "view_dashboard", None)
            set_locked = getattr(dash, "set_overlay_locked", None)
            if callable(set_locked):
                try:
                    set_locked(bool(captions_locked))
                except Exception:
                    pass
            try:
                self.view_settings.set_desktop_captions_locked(bool(captions_locked))
            except Exception:
                pass
        self._sync_settings_overlay_runtime_state()

    def _on_manual_submit(self, _source: str, text: str) -> None:
        async def _task():
            await self.controller.submit_text(text)

        self.page.run_task(_task)

    async def _on_page_resized(self, e) -> None:
        # r635: async + debounced (a drag fires dozens of events); the last
        # one in a 0.5 s burst reads the size on the loop and writes the
        # settings file on a worker thread. Later hooks chain onto this
        # (dashboard popup / steam tab strip) and both handle a coroutine.
        try:
            self._page_resize_gen = getattr(self, "_page_resize_gen", 0) + 1
            gen = self._page_resize_gen
            await asyncio.sleep(0.5)
            if gen != self._page_resize_gen:
                return
            settings = getattr(self.controller, "settings", None)
            if settings is None:
                return
            w = int(self.page.window.width or 0)
            h = int(self.page.window.height or 0)
            if w >= MIN_WINDOW_WIDTH and h >= MIN_WINDOW_HEIGHT:
                settings.ui.window_width = w
                settings.ui.window_height = h
                await asyncio.to_thread(
                    save_settings, self.controller.config_path, settings)
        except Exception:
            pass

    def _dashboard_is_active(self) -> bool:
        """Is the dashboard the view currently on screen?

        r372: this reads `_inner_content.content`, which is what view switching
        assigns (see _select_nav_index). It must NOT read `content_area.content`
        — that is the Column holding [top nav bar, view container], so comparing
        it to the dashboard is never true. Every keyboard shortcut was guarded
        on that comparison and therefore never fired: Ctrl+F from the day it was
        added, and Tab-to-swap-languages since the top nav bar appeared.
        """
        dashboard = getattr(self, "view_dashboard", None)
        if dashboard is None:
            return False
        inner = getattr(self, "_inner_content", None)
        return getattr(inner, "content", None) is dashboard

    def _on_keyboard_event(self, event) -> None:
        key = getattr(event, "key", None)
        dashboard = getattr(self, "view_dashboard", None)
        on_dashboard = self._dashboard_is_active()

        # r372: unconditional, so "nothing happened" can be told apart from
        # "the key never arrived". Only modified keys and Tab/Escape — plain
        # typing would flood the log.
        if key in ("Tab", "Escape") or any(
            bool(getattr(event, modifier, False)) for modifier in ("ctrl", "alt", "meta")
        ):
            logger.info(
                "[Keyboard] key=%r ctrl=%s shift=%s alt=%s meta=%s dashboard_active=%s",
                key,
                bool(getattr(event, "ctrl", False)),
                bool(getattr(event, "shift", False)),
                bool(getattr(event, "alt", False)),
                bool(getattr(event, "meta", False)),
                on_dashboard,
            )

        # r371: Ctrl+F opens find-in-chat, Esc closes it — the shortcut every
        # other program has. Both are scoped to the dashboard so they cannot
        # steal the key from Settings or a dialog.
        if on_dashboard and isinstance(key, str) and key.lower() == "f":
            if bool(getattr(event, "ctrl", False)) and not bool(
                getattr(event, "alt", False)
            ) and not bool(getattr(event, "meta", False)):
                # find-in-chat belongs to the VRC chat tab; on the Steam tab
                # the (permanently mounted, invisible) find bar would steal
                # focus and swallow all typing
                if getattr(dashboard, "_chat_tab", "") != "steam":
                    opener = getattr(dashboard, "open_find_bar", None)
                    if callable(opener):
                        opener()
                return
        # beta/steam-bridge: Ctrl+V with an IMAGE in the clipboard queues it as an
        # attachment in the Steam tab. Text clipboards return False so the normal
        # text paste proceeds untouched.
        if on_dashboard and isinstance(key, str) and key.lower() == "v":
            if bool(getattr(event, "ctrl", False)) and not bool(
                getattr(event, "alt", False)
            ) and not bool(getattr(event, "meta", False)):
                if getattr(dashboard, "_chat_tab", "") == "steam":
                    with contextlib.suppress(Exception):
                        _sv = getattr(dashboard, "_steam_view", None)
                        if _sv is not None and callable(getattr(_sv, "paste_image", None)):
                            _sv.paste_image()
                else:
                    # r515: Chat tab — an image in the clipboard is read by the
                    # OCR module and logged here; it is never sent to VRChat.
                    with contextlib.suppress(Exception):
                        _po = getattr(dashboard, "paste_ocr_image", None)
                        if callable(_po):
                            _po()
        # Ctrl+Z right after sending: Flutter's own undo restores a stale
        # snapshot (the message minus its last few characters), so the
        # dashboard puts the exact sent text back once the native undo ran.
        if on_dashboard and isinstance(key, str) and key.lower() == "z":
            if bool(getattr(event, "ctrl", False)) and not any(
                bool(getattr(event, modifier, False)) for modifier in ("shift", "alt", "meta")
            ):
                undo = getattr(dashboard, "undo_last_send", None)
                if callable(undo):
                    with contextlib.suppress(Exception):
                        undo()
        # r375: Enter steps to the next match (Shift+Enter the previous) while
        # the find bar is open. The field's own on_submit does this too; which
        # of the two actually fires is a Flet detail, so both are wired and the
        # dashboard collapses a double-step from one keypress.
        if on_dashboard and key == "Enter":
            is_open = getattr(dashboard, "is_find_bar_open", None)
            if callable(is_open):
                try:
                    if is_open():
                        step = getattr(
                            dashboard,
                            "find_prev" if bool(getattr(event, "shift", False))
                            else "find_next",
                            None,
                        )
                        if callable(step):
                            step()
                            return
                except Exception:
                    logger.exception("Failed to step the chat find bar")

        if on_dashboard and key == "Escape":
            closer = getattr(dashboard, "close_find_bar", None)
            if callable(closer):
                try:
                    if closer():
                        return
                except Exception:
                    logger.exception("Failed to close the chat find bar")

        if key != "Tab":
            return
        if any(
            bool(getattr(event, modifier, False)) for modifier in ("shift", "ctrl", "alt", "meta")
        ):
            return
        if not on_dashboard:
            return

        handler = getattr(dashboard, "handle_message_input_tab_key", None)
        if callable(handler):
            handler()

    def _log_basic(self, message: str, *, level: int = logging.INFO) -> None:
        controller = getattr(self, "controller", None)
        log_basic = getattr(controller, "log_basic", None)
        if callable(log_basic):
            log_basic(message, level=level)
            return
        logger.log(level, message)

    def _log_detailed(self, message: str, *, level: int = logging.INFO) -> None:
        controller = getattr(self, "controller", None)
        log_detailed = getattr(controller, "log_detailed", None)
        if callable(log_detailed):
            log_detailed(message, level=level)
            return
        logger.log(level, message)

    def _revert_dashboard_translation_toggle(self) -> None:
        self._set_dashboard_translation_visual_state(False)

    def _set_dashboard_translation_visual_state(self, enabled: bool) -> None:
        dash = getattr(self, "view_dashboard", None)
        set_translation_enabled = getattr(dash, "set_translation_enabled", None)
        if callable(set_translation_enabled):
            try:
                set_translation_enabled(enabled)
            except Exception:
                logger.exception("Failed to update dashboard translation toggle")

    def _dashboard_managed_auth_action(self) -> str:
        action = getattr(self.controller, "dashboard_managed_auth_action", None)
        if not callable(action):
            return "continue"
        try:
            return str(action())
        except Exception:
            logger.exception("Failed to evaluate managed auth dashboard gate")
            return "prompt"

    def _on_translation_toggle(self, enabled: bool) -> bool:
        self._log_basic(f"[Dashboard] Translation toggle requested: enabled={enabled}")
        self._log_detailed(
            "[Dashboard] Translation toggle detail: "
            f"dashboard_state={getattr(getattr(self, 'view_dashboard', None), 'is_translation_on', None)} "
            f"overlay_state={getattr(self, 'overlay_state', 'unknown')}"
        )
        _dash = getattr(self, "view_dashboard", None)
        if (not enabled and _dash is not None
                and getattr(_dash, "translation_needs_key", False)
                and getattr(_dash, "_translation_showing_warning", False)
                and not getattr(self, "_key_heal_busy", False)):
            # r603: the click bounced off a (possibly stale) needs-key flag.
            # Re-verify saved keys in the background and finish the user's
            # intent — a transient verification failure used to wedge the
            # toggle until an app restart.
            self._key_heal_busy = True
            self.page.run_task(self._self_heal_translation_key)
        if enabled:
            managed_auth_action = self._dashboard_managed_auth_action()
            if managed_auth_action in {"prompt", "in_progress"}:
                self._revert_dashboard_translation_toggle()
                if managed_auth_action == "prompt":
                    self.show_discord_managed_auth_dialog(preview=False)
                return False

        async def _task():
            await self.controller.set_translation_enabled(enabled)

        self.page.run_task(_task)
        return True

    def _speaker_in_room(self, name: str) -> bool:
        try:
            roster = getattr(self.controller, "_vrc_roster", None)
            names = roster.active_names() if roster is not None else None
            if not names:
                return False
            from puripuly_heart.core.vrchat_roster import norm_name

            return norm_name(name) in names
        except Exception:
            return False

    async def _self_heal_translation_key(self) -> None:
        try:
            await self._startup_heal_key_verification()
            verify = getattr(self.controller, "_verify_and_update_status", None)
            if callable(verify):
                await verify()
            dash = getattr(self, "view_dashboard", None)
            if dash is not None and not getattr(dash, "translation_needs_key", True):
                await self.controller.set_translation_enabled(True)
                self._set_dashboard_translation_visual_state(True)
        except Exception:
            logger.exception("Translation key self-heal failed")
        finally:
            self._key_heal_busy = False

    def _peer_source_display_args(self, value: str) -> tuple[str, str]:
        """(label, kind) for the PEER source pill from the stored setting."""
        try:
            from puripuly_heart.config.process_capture_target import (
                parse_process_capture_target,
            )
            target = parse_process_capture_target(value)
        except Exception:
            target = None
        if target is not None:
            from puripuly_heart.ui.win_icons import true_cased_basename
            base = true_cased_basename(
                getattr(target, "executable_identity", "") or "")
            if not base:
                # kinds without an executable path (e.g. Discord channels)
                # fall back to the friendly display name
                try:
                    from puripuly_heart.config.process_capture_target import (
                        process_capture_display_name,
                    )
                    base = process_capture_display_name(value) or str(
                        getattr(target, "kind", "app"))
                except Exception:
                    base = str(getattr(target, "kind", "app"))
            # r623: every capture target IS an exe — the extension says
            # nothing, so labels show "VRCX", not "VRCX.exe"
            if base.lower().endswith(".exe"):
                base = base[:-4]
            return base, str(getattr(target, "kind", "generic"))
        if (value or "").strip():
            return value, "device"
        # same word the Settings picker uses for the empty selection
        return t("settings.default_option", default="Auto"), "device"

    def _peer_source_icon_src(self, value: str) -> str | None:
        try:
            from puripuly_heart.config.process_capture_target import (
                parse_process_capture_target,
            )
            target = parse_process_capture_target(value)
            if target is not None:
                from puripuly_heart.ui.win_icons import (
                    exe_icon_png, target_exe_path,
                )
                ident = target_exe_path(target)
                if ident:
                    return exe_icon_png(ident)
        except Exception:
            pass
        return None

    def _sync_peer_source_display(self, available: bool = True) -> None:
        dash = getattr(self, "view_dashboard", None)
        settings = getattr(self.controller, "settings", None)
        if dash is None or settings is None:
            return
        # r635: remember what was pushed so a locale switch can re-label the
        # pill without resetting an "unavailable" mark
        self._peer_source_last_available = bool(available)
        value = str(getattr(settings.desktop_audio, "output_device", "") or "")
        label, kind = self._peer_source_display_args(value)
        with contextlib.suppress(Exception):
            dash.set_peer_source_display(
                label, kind, available=available,
                icon_src=self._peer_source_icon_src(value))

    def _relabel_peer_source_display(self) -> None:
        # r635: the empty selection renders t("settings.default_option"), which
        # the dashboard keeps as a literal string - after a UI language switch
        # the PEER pill still read the old word. Re-run the label with the
        # availability last pushed (never flips an "unavailable" pill back).
        self._sync_peer_source_display(
            available=getattr(self, "_peer_source_last_available", True))

    def _build_peer_source_options(self):
        audio = getattr(self.view_settings, "_audio_settings", None)
        return audio._get_desktop_output_options() if audio else []

    def _refresh_peer_source_options_async(self) -> None:
        # r609: device + process enumeration takes a beat — build it off
        # the click path so the picker opens instantly from cache
        import threading

        def _work():
            try:
                self._peer_source_options_cache =                     self._build_peer_source_options()
            except Exception:
                logger.debug("peer source prefetch failed", exc_info=True)
        threading.Thread(target=_work, name="peer-src-prefetch",
                         daemon=True).start()

    def _on_peer_source_click(self) -> None:
        try:
            options = getattr(self, "_peer_source_options_cache", None)
            if not options:
                options = self._build_peer_source_options()
        except Exception:
            logger.exception("peer source options failed")
            return
        # a fresh list for the NEXT open (apps launch/close between opens)
        self._refresh_peer_source_options_async()
        if not options or not self.page:
            return
        from puripuly_heart.ui.components.settings import SettingsModal
        modal = SettingsModal(
            self.page,
            t("settings.section.loopback_audio"),
            options,
            self._on_peer_source_selected,
            show_description=False,
        )
        current = str(getattr(self.controller.settings.desktop_audio,
                              "output_device", "") or "")
        modal.open(current)

    def _on_peer_source_selected(self, value: str) -> None:
        import copy
        # keep the Settings view's draft in sync so its next save can't
        # stomp this pick back (its _audio_settings owns a local copy)
        with contextlib.suppress(Exception):
            audio = getattr(self.view_settings, "_audio_settings", None)
            if audio is not None:
                audio.desktop_output_device = value
        with contextlib.suppress(Exception):
            # the view's own draft too — any later non-audio Settings save
            # emits that draft wholesale and would revert this pick
            draft = getattr(self.view_settings, "_settings", None)
            if draft is not None:
                draft.desktop_audio.output_device = str(value or "")
        with contextlib.suppress(Exception):
            self.view_settings._sync_general_audio_card_texts()
        dash = getattr(self, "view_dashboard", None)
        if dash is not None:
            label, kind = self._peer_source_display_args(str(value or ""))
            self._peer_source_last_available = True     # r635: direct push
            with contextlib.suppress(Exception):
                dash.set_peer_source_display(
                    label, kind, available=True,
                    icon_src=self._peer_source_icon_src(str(value or "")))

        async def _task():
            settings = self.controller.settings
            if settings is None:
                return
            updated = copy.deepcopy(settings)
            updated.desktop_audio.output_device = str(value or "")
            await self.controller.apply_settings(updated)
        self._queue_settings_mutation_task(_task)

    def _on_stt_toggle(self, enabled: bool) -> None:
        self._log_basic(f"[Dashboard] STT toggle requested: enabled={enabled}")
        self._log_detailed(
            "[Dashboard] STT toggle detail: "
            f"dashboard_state={getattr(getattr(self, 'view_dashboard', None), 'is_stt_on', None)} "
            f"overlay_state={getattr(self, 'overlay_state', 'unknown')}"
        )

        async def _task():
            await self.controller.set_stt_enabled(enabled)

        self.page.run_task(_task)

    def _on_overlay_toggle(self, enabled: bool) -> None:
        self._log_basic(f"[Dashboard] Overlay toggle requested: enabled={enabled}")
        self._log_detailed(
            "[Dashboard] Overlay toggle detail: "
            f"overlay_state={getattr(self, 'overlay_state', 'unknown')} "
            f"failure_reason={getattr(self, 'overlay_failure_reason', None)}"
        )

        async def _task():
            await self.controller.set_overlay_enabled(enabled)

        self.page.run_task(_task)

    def _on_peer_translation_toggle(self, enabled: bool) -> None:
        self._log_basic(f"[Dashboard] Peer toggle requested: enabled={enabled}")
        self._log_detailed(
            "[Dashboard] Peer toggle detail: "
            f"overlay_state={getattr(self, 'overlay_state', 'unknown')} "
            f"failure_reason={getattr(self, 'overlay_failure_reason', None)}"
        )

        controller = getattr(self, "controller", None)
        settings = getattr(controller, "settings", None)
        ui_settings = getattr(settings, "ui", None)
        if (
            enabled
            and ui_settings is not None
            and not getattr(ui_settings, "peer_translation_eula_accepted", False)
        ):
            self._show_peer_translation_eula(self._accept_peer_translation_eula_and_enable)
            return

        async def _task():
            await self.controller.set_peer_translation_enabled(enabled)

        self.page.run_task(_task)

    def _on_language_change(
        self,
        source_code: str,
        target_code: str,
        peer_source_code: str = "",
        peer_target_code: str = "",
        preset_index: int | None = None,
        extra_target_codes: list[str] | None = None,
        extra_peer_source_codes: list[str] | None = None,
        extra_peer_target_codes: list[str] | None = None,
    ) -> None:
        if self.controller.settings is None:
            return
        settings = self.controller.settings
        previous_source_code = settings.languages.source_language
        previous_target_code = settings.languages.target_language
        previous_peer_source_code = getattr(settings.languages, "peer_source_language", "")
        previous_peer_target_code = getattr(settings.languages, "peer_target_language", "")
        self._log_basic(
            "[Dashboard] Language change requested: "
            f"source={previous_source_code}->{source_code} "
            f"target={previous_target_code}->{target_code} "
            f"peer_source={previous_peer_source_code}->{peer_source_code} "
            f"peer_target={previous_peer_target_code}->{peer_target_code}"
        )
        self._log_detailed(
            f"[Dashboard] Language change detail: overlay_state={getattr(self, 'overlay_state', 'unknown')}"
        )

        # Check STT provider compatibility and show warning if needed. Each
        # channel checks ITS OWN provider — the peer channel used to be checked
        # against the mic's provider, so unsupported peer languages slipped by.
        stt_provider = settings.provider.stt.value
        peer_stt_provider = getattr(settings.provider, "peer_stt", settings.provider.stt).value
        # A tab switch may PIN different models — warn against the models the
        # target tab will actually use, not the outgoing tab's (switching from
        # a Parakeet tab to a Qwen/Chinese tab flashed a bogus incompatibility
        # toast for the first second otherwise).
        if preset_index is not None and 0 <= preset_index < len(settings.languages.presets):
            _target_preset = settings.languages.presets[preset_index]
            stt_provider = (getattr(_target_preset, "stt_provider", "") or stt_provider)
            peer_stt_provider = (
                getattr(_target_preset, "peer_stt_provider", "") or peer_stt_provider
            )
        warning = None
        if source_code != previous_source_code:
            warning = get_stt_compatibility_warning(source_code, stt_provider)
        if not warning and peer_source_code and peer_source_code != previous_peer_source_code:
            warning = get_stt_compatibility_warning(peer_source_code, peer_stt_provider)
        if warning:
            snackbar = ft.SnackBar(
                ft.Text(t(warning.key, language=language_name(warning.language_code))),
                bgcolor=ft.Colors.ORANGE_700,
                duration=4000,
                behavior=ft.SnackBarBehavior.FLOATING,
                margin=ft.margin.only(bottom=90),
                padding=20,
            )
            self._mark_launch_high_priority_feedback_shown("stt_compatibility", snackbar)
            self.page.open(snackbar)

        # Coalesce rapid language switches (e.g. cycling favorites) into a single apply.
        # Each switch otherwise fires a full peer-pipeline rebuild, and a fast burst of
        # rebuilds can leave the peer STT re-initializing in a ~5s loop. We debounce so
        # only the final selection (after a short quiet period) actually applies.
        self._language_change_gen = getattr(self, "_language_change_gen", 0) + 1
        _params = dict(
            source_code=source_code,
            target_code=target_code,
            peer_source_code=peer_source_code,
            peer_target_code=peer_target_code,
            preset_index=preset_index,
            extra_target_codes=extra_target_codes,
            extra_peer_source_codes=extra_peer_source_codes,
            extra_peer_target_codes=extra_peer_target_codes,
        )

        async def _debounced_apply(_gen=self._language_change_gen, _p=_params):
            import asyncio
            try:
                await asyncio.sleep(0.5)
            except asyncio.CancelledError:
                return
            if _gen != self._language_change_gen:
                return  # superseded by a newer switch

            async def _task():
                await self.controller.on_dashboard_language_change(**_p)
                # Push the new language into the RUNNING OCR overlay so its
                # translation target (your reading language) updates live —
                # otherwise OCR keeps the target it had when you toggled it
                # on, and text in that language is hidden by foreign-only.
                with contextlib.suppress(Exception):
                    self._ocr_manager._reload_live()

            self._queue_settings_mutation_task(_task)

        self.page.run_task(_debounced_apply)

    def _on_filter_peer_change(self, enabled: bool) -> None:
        async def _task():
            settings = self.controller.settings
            if settings is None:
                return
            import copy
            updated = copy.deepcopy(settings)
            updated.ui.filter_peer_by_target_languages = bool(enabled)
            await self.controller.apply_settings(updated)
        self._queue_settings_mutation_task(_task)

    def _stt_key_flags_from_settings(self, settings) -> dict:
        """Return {provider_value: True/False} indicating whether each STT provider has its API key set."""
        try:
            from puripuly_heart.config.settings import STTProviderName
            verified = getattr(settings, "api_key_verified", None)
            alibaba_ok = (
                bool(getattr(verified, "alibaba_beijing", False))
                or bool(getattr(verified, "alibaba_singapore", False))
            )
            return {
                STTProviderName.LOCAL_QWEN.value: True,  # no key needed
                STTProviderName.QWEN_ASR.value: alibaba_ok,
                STTProviderName.DEEPGRAM.value: bool(getattr(verified, "deepgram", False)),
                STTProviderName.SONIOX.value: bool(getattr(verified, "soniox", False)),
                STTProviderName.GEMINI_TRANSCRIBE.value: bool(getattr(verified, "google", False)),
                STTProviderName.ELEVENLABS_SCRIBE.value: bool(getattr(verified, "elevenlabs", False)),
                STTProviderName.CUSTOM_STT.value: True,  # own server, key optional
            }
        except Exception:
            return {}

    def _translator_key_flags_from_settings(self, settings) -> dict:
        """Return {model_value: True/False} indicating whether each translator model has its API key."""
        try:
            from puripuly_heart.config.settings import TranslationModel
            verified = getattr(settings, "api_key_verified", None)
            google_ok = bool(getattr(verified, "google", False))
            openrouter_ok = bool(getattr(verified, "openrouter", False))
            deepseek_ok = bool(getattr(verified, "deepseek", False))
            openai_ok = bool(getattr(verified, "openai", False))
            alibaba_ok = (
                bool(getattr(verified, "alibaba_beijing", False))
                or bool(getattr(verified, "alibaba_singapore", False))
            )
            deepl_ok = bool(getattr(verified, "deepl", False))
            return {
                # Managed free allowance retired — both need a real key now.
                TranslationModel.GEMMA4.value: openrouter_ok,
                TranslationModel.DEEPSEEK_V4_FLASH.value: openrouter_ok or deepseek_ok,
                TranslationModel.DEEPSEEK_V4_PRO.value: deepseek_ok,
                TranslationModel.GPT_6_LUNA.value: openai_ok,
                TranslationModel.GPT_61_SOL.value: openai_ok,
                TranslationModel.GEMINI_3_FLASH.value: google_ok,
                TranslationModel.GEMINI_31_FLASH_LITE.value: google_ok,
                TranslationModel.QWEN_35_PLUS.value: openrouter_ok or alibaba_ok,
                TranslationModel.DEEPL.value: deepl_ok,
                TranslationModel.GOOGLE_TRANSLATE.value: True,    # free web
                TranslationModel.INDEX_TRANSLATE.value: True,     # free, no key
                TranslationModel.BING.value: True,                # free web
                TranslationModel.PAPAGO.value: True,              # free web
                TranslationModel.LOCAL_LLM.value: True,           # local, no key
            }
        except Exception:
            return {}

    def _on_settings_changed(self, settings) -> None:
        with contextlib.suppress(Exception):
            # derive from the INCOMING settings — controller.settings is
            # still the pre-apply value at this point (review defect #6)
            value = str(getattr(settings.desktop_audio,
                                "output_device", "") or "")
            label, kind = self._peer_source_display_args(value)
            dash = getattr(self, "view_dashboard", None)
            if dash is not None:
                self._peer_source_last_available = True     # r635: direct push
                dash.set_peer_source_display(
                    label, kind, available=True,
                    icon_src=self._peer_source_icon_src(value))
        # For values that can be toggled from the dashboard (not just settings view),
        # merge the live controller state so a stale settings-view draft can't overwrite
        # a dashboard toggle the user just made.
        _live = getattr(self.controller, "settings", None)
        if settings is not None and _live is not None:
            try:
                if getattr(settings, "osc", None) and getattr(_live, "osc", None):
                    settings.osc.vrc_mic_intercept = _live.osc.vrc_mic_intercept
            except Exception:
                pass
            try:
                if getattr(settings, "ui", None) and getattr(_live, "ui", None):
                    settings.ui.chatbox_send_peer = _live.ui.chatbox_send_peer
            except Exception:
                pass

        # Sync transliteration display flags directly to dashboard
        dash = getattr(self, "view_dashboard", None)
        if dash is not None and settings is not None:
            _ui = getattr(settings, "ui", None)
            dash.show_pinyin = bool(getattr(_ui, "show_pinyin", False))
            dash.show_romaji = bool(getattr(_ui, "show_romaji", False))
            dash.send_pinyin = bool(getattr(_ui, "send_pinyin", False))
            dash.send_romaji = bool(getattr(_ui, "send_romaji", False))
            dash._show_pending_echo = bool(getattr(_ui, "show_pending_echo", True))
            dash._chat_log_format = str(getattr(
                _ui, "chat_log_format", "orig_read_trans"))
            new_chatbox_peer = bool(getattr(_ui, "chatbox_send_peer", False))
            if dash._chatbox_send_peer != new_chatbox_peer:
                dash._chatbox_send_peer = new_chatbox_peer
                try:
                    dash._refresh_chatbox_peer_btn()
                except Exception:
                    pass
            new_self_in_overlay = bool(getattr(_ui, "self_in_overlay", True))
            dash._self_in_overlay = new_self_in_overlay
            dash._overlay_peer_live_preview = bool(getattr(
                getattr(settings, "overlay", None), "peer_live_preview", True))
            dash._typed_in_overlay = bool(getattr(_ui, "typed_in_overlay", True))
            # "Separate text translation" applies live: swap the unified /
            # two-card layout without a restart.
            try:
                dash.set_unified_translation(
                    bool(getattr(_ui, "unified_translation_ui", True)))
            except Exception:
                logger.exception("unified-translation live toggle failed")
            # Keep the gear menu's "Auto detect voice" pill state current.
            try:
                dash._auto_detect_voice = bool(getattr(
                    getattr(settings, "languages", None),
                    "auto_detect_peer_voice", False))
            except Exception:
                pass
            # Initialize the overlay lock icon and VR/PC mode chip from settings at
            # startup so they reflect reality before the user first toggles overlay.
            try:
                _overlay = getattr(settings, "overlay", None)
                _desktop_flet = getattr(_overlay, "desktop_flet", None)
                set_locked = getattr(dash, "set_overlay_locked", None)
                if _desktop_flet is not None and callable(set_locked):
                    set_locked(bool(getattr(_desktop_flet, "locked", False)))
                if _overlay is not None:
                    dash._overlay_target_pref = (
                        "desktop"
                        if str(getattr(_overlay, "target", "steamvr")).lower() == "desktop"
                        else "steamvr"
                    )
                    dash._overlay_auto_switch = bool(getattr(_overlay, "auto_switch", True))
                    dash._overlay_single_turn = bool(getattr(_overlay, "single_turn_mode", True))
                    dash._overlay_show_original = effective_show_peer_original(settings)
                    dash._overlay_show_translation = bool(getattr(_overlay, "show_translation", True))
                    dash._overlay_show_romanization = bool(getattr(_overlay, "show_romanization", True))
                    dash._overlay_show_pinyin = bool(getattr(_overlay, "show_pinyin", True))
                    dash._overlay_show_romaji = bool(getattr(_overlay, "show_romaji", True))
                    dash._overlay_show_romaja = bool(getattr(_overlay, "show_romaja", True))
                    dash._overlay_show_latin = bool(getattr(_overlay, "show_latin", True))
            except Exception:
                pass
            try:
                self._sync_settings_overlay_runtime_state()
            except Exception:
                pass
            _audio = getattr(settings, "audio", None)
            _input_device = getattr(_audio, "input_device", "") or ""
            try:
                set_dev = getattr(dash, "set_stt_input_device", None)
                if callable(set_dev):
                    set_dev(_input_device)
            except Exception:
                pass
            _osc = getattr(settings, "osc", None)
            new_mute_sync = bool(getattr(_osc, "vrc_mic_intercept", False))
            if getattr(dash, "_vrc_mute_sync", None) != new_mute_sync:
                dash._vrc_mute_sync = new_mute_sync
                try:
                    dash._refresh_vrc_mute_sync_btn()
                except Exception:
                    pass
            self._sync_translator_label(settings)
            self._sync_stt_label(settings)
            try:
                set_flags = getattr(dash, "set_stt_key_flags", None)
                if callable(set_flags):
                    set_flags(self._stt_key_flags_from_settings(settings))
            except Exception:
                pass
            try:
                set_trans_flags = getattr(dash, "set_translator_key_flags", None)
                if callable(set_trans_flags):
                    set_trans_flags(self._translator_key_flags_from_settings(settings))
            except Exception:
                pass

        async def _task():
            await self.controller.apply_settings(settings)
            self._sync_microphone_test_dialog_if_inactive()

        self._queue_settings_mutation_task(_task)

    def _sync_dashboard_from_controller_settings(self) -> None:
        with contextlib.suppress(Exception):
            self._sync_peer_source_display()
        """Sync dashboard button states from the loaded controller settings on startup."""
        s = getattr(self.controller, "settings", None)
        if s is None:
            return
        dash = getattr(self, "view_dashboard", None)
        if dash is None:
            return
        try:
            new_mute_sync = bool(getattr(getattr(s, "osc", None), "vrc_mic_intercept", True))
            dash._vrc_mute_sync = new_mute_sync
            dash._refresh_vrc_mute_sync_btn()
        except Exception:
            pass
        try:
            new_peer = bool(getattr(getattr(s, "ui", None), "chatbox_send_peer", False))
            dash._chatbox_send_peer = new_peer
            dash._refresh_chatbox_peer_btn()
        except Exception:
            pass
        try:
            dash._loopback_selected_only = bool(
                getattr(getattr(s, "ui", None), "loopback_selected_languages_only", False)
            )
            dash._loopback_translation_only = bool(
                getattr(getattr(s, "ui", None), "chatbox_send_peer_translation_only", False)
            )
        except Exception:
            pass
        try:
            preset = getattr(getattr(getattr(s, "overlay", None), "desktop_flet", None), "size_preset", None)
            set_size = getattr(dash, "set_overlay_size_preset", None)
            if preset and callable(set_size):
                set_size(preset)
        except Exception:
            pass
        try:
            self._sync_stt_label(s)
        except Exception:
            pass
        try:
            set_stt_flags = getattr(dash, "set_stt_key_flags", None)
            if callable(set_stt_flags):
                set_stt_flags(self._stt_key_flags_from_settings(s))
        except Exception:
            pass
        try:
            set_trans_flags = getattr(dash, "set_translator_key_flags", None)
            if callable(set_trans_flags):
                set_trans_flags(self._translator_key_flags_from_settings(s))
        except Exception:
            pass

    def _sync_stt_label(self, settings) -> None:
        dash = getattr(self, "view_dashboard", None)
        if dash is None or settings is None:
            return
        try:
            from puripuly_heart.config.settings import STTProviderName
            from puripuly_heart.ui.i18n import provider_label
            provider = getattr(getattr(settings, "provider", None), "stt", None)
            if provider is None:
                return
            val = provider.value if hasattr(provider, "value") else str(provider)
            label = provider_label(val)
            set_fn = getattr(dash, "set_stt_provider_label", None)
            if callable(set_fn):
                set_fn(label, val)
            # Peer STT label (so the PEER tooltip shows its model like MIC does)
            peer_provider = getattr(getattr(settings, "provider", None), "peer_stt", None)
            if peer_provider is not None:
                pval = peer_provider.value if hasattr(peer_provider, "value") else str(peer_provider)
                set_peer_fn = getattr(dash, "set_peer_stt_provider_label", None)
                if callable(set_peer_fn):
                    set_peer_fn(provider_label(pval), pval)
        except Exception:
            pass

    def _sync_translator_label(self, settings) -> None:
        dash = getattr(self, "view_dashboard", None)
        if dash is None or settings is None:
            return
        try:
            from puripuly_heart.config.settings import TranslationModel
            from puripuly_heart.ui.views.settings import _TRANSLATION_MODEL_LABEL_KEYS
            from puripuly_heart.ui.i18n import t
            translation = getattr(settings, "translation", None)
            model_val = getattr(translation, "model", None)
            matched = None
            for m in TranslationModel:
                if m.value == model_val or m == model_val:
                    matched = m
                    break
            if matched is not None and matched in _TRANSLATION_MODEL_LABEL_KEYS:
                label = t(_TRANSLATION_MODEL_LABEL_KEYS[matched])
                # Show the fallback honestly: "Gemini 3 Flash → Bing" when the
                # selected model has no working key and free Bing actually
                # translates — a plain green "Gemini 3 Flash" was a lie.
                fallback = getattr(self.controller, "llm_fallback_engine", "")
                if fallback:
                    label = f"{label} → {fallback}"
                dash.set_translator_label(label, model_value=matched.value)
        except Exception:
            pass

    # ── avatar menu controls (OSC) ──────────────────────────────────────
    def _avatar_state(self, key: str):
        dash = getattr(self, "view_dashboard", None)
        settings = getattr(self.controller, "settings", None)
        if dash is None or settings is None:
            return None
        contract = getattr(dash, "_overlay_peer_contract", None)
        if key == "talk":
            return bool(dash.is_stt_on)
        if key == "trans":
            return bool(dash.is_translation_on)
        if key == "listen":
            return bool(contract.peer.intent_enabled) if contract is not None else None
        if key == "captions":
            return bool(contract.overlay.intent_enabled) if contract is not None else None
        if key == "mute_sync":
            return bool(getattr(dash, "_vrc_mute_sync", False))
        if key == "chatbox_source":
            return bool(settings.osc.chatbox_include_source)
        if key == "live_preview":
            return bool(getattr(settings.osc, "chatbox_live_preview", True))
        if key == "preset":
            return int(getattr(dash, "_active_preset", 0) or 0)
        return None

    def _apply_avatar_state(self, key: str, value) -> None:
        """Set one app state from the avatar menu (runs on the page loop)."""
        import copy

        dash = self.view_dashboard
        logger.info("[AvatarOSC] %s -> %s", key, value)
        if key == "talk":
            dash._toggle_stt()
        elif key == "trans":
            dash._toggle_translation()
        elif key == "listen":
            with contextlib.suppress(Exception):
                dash._row_peer.set_loading(True)
            dash._toggle_peer_translation()
        elif key == "captions":
            with contextlib.suppress(Exception):
                dash._row_overlay.set_loading(True)
            dash._toggle_overlay()
        elif key == "mute_sync":
            dash._on_vrc_mute_sync_click()  # only possible while the mic is on
        elif key == "preset":
            presets = getattr(dash, "_preset_data", None) or []
            if 0 <= int(value) < len(presets):
                dash._on_preset_tab_click(int(value))
        elif key in ("chatbox_source", "live_preview"):
            hub = getattr(self.controller, "hub", None)
            if key == "chatbox_source":
                with contextlib.suppress(Exception):
                    hub.chatbox_include_source = bool(value)
                    dash.set_chatbox_format_state(
                        bool(value), bool(getattr(hub, "chatbox_reading_only", False))
                    )
            else:
                with contextlib.suppress(Exception):
                    hub.chatbox_live_preview = bool(value)

            async def _task():
                settings = self.controller.settings
                if settings is None:
                    return
                updated = copy.deepcopy(settings)
                if key == "chatbox_source":
                    updated.osc.chatbox_include_source = bool(value)
                else:
                    updated.osc.chatbox_live_preview = bool(value)
                await self.controller.apply_settings(updated)

            self._queue_settings_mutation_task(_task)

    def _send_avatar_parameter(self, name: str, value) -> None:
        send = getattr(self.controller, "send_avatar_parameter", None)
        if callable(send):
            send(name, value)

    def on_avatar_parameter(self, name: str, value) -> None:
        with contextlib.suppress(Exception):
            self.avatar_controls.on_parameter(name, value)
        self._ensure_avatar_sync_loop()

    def on_avatar_change(self) -> None:
        # a newly loaded avatar starts from its own defaults: send the app's
        # real state once it has finished loading
        async def _later():
            import asyncio as _aio

            await _aio.sleep(1.5)
            with contextlib.suppress(Exception):
                self.avatar_controls.sync(force=True)

        with contextlib.suppress(Exception):
            self.page.run_task(_later)
        self._ensure_avatar_sync_loop()

    def _ensure_avatar_sync_loop(self) -> None:
        task = getattr(self, "_avatar_sync_task", None)
        if task is not None and not task.done():
            return

        async def _loop():
            import asyncio as _aio

            # app-side changes (buttons, settings, hotkeys) reach the avatar
            # within a second, whichever code path made them
            while True:
                await _aio.sleep(1.0)
                with contextlib.suppress(Exception):
                    if getattr(self.controller.settings.osc, "avatar_controls", False):
                        self.avatar_controls.sync()

        with contextlib.suppress(Exception):
            self._avatar_sync_task = self.page.run_task(_loop)

    # ── floating chat window ────────────────────────────────────────────
    def _floating_chat_is_open(self) -> bool:
        proc = getattr(self, "_floating_chat_proc", None)
        return proc is not None and proc.poll() is None

    def _toggle_floating_chat(self) -> None:
        if self._floating_chat_is_open():
            with contextlib.suppress(Exception):
                self._floating_chat_proc.terminate()
            return

        async def _open() -> None:
            import subprocess as _sp
            import sys as _sys

            from puripuly_heart.ui.floating_chat_server import FloatingChatHub
            from puripuly_heart.ui.i18n import get_locale

            hub = getattr(self, "_floating_chat_hub", None)
            if hub is None:
                hub = FloatingChatHub(on_submit=self.view_dashboard._on_submit)
                self._floating_chat_hub = hub
            port = await hub.start()
            self.view_dashboard.on_chat_entry_mirror = hub.publish
            args = (
                [_sys.executable]
                if getattr(_sys, "frozen", False)
                else [_sys.executable, "-m", "puripuly_heart.main"]
            ) + ["--floating-chat", "--port", str(port), "--token", hub.token,
                 "--locale", get_locale() or "en"]
            try:
                self._floating_chat_proc = _sp.Popen(args, close_fds=True)
            except Exception:
                logger.exception("Failed to open the floating chat window")

        with contextlib.suppress(Exception):
            self.page.run_task(_open)

    def _active_translator_is_deepl(self) -> bool:
        return self._current_translator_model_value() == "deepl"

    def _active_translator_is_openai(self) -> bool:
        return self._current_translator_model_value() in ("gpt6_luna", "gpt61_sol")

    def _on_openai_usage(self, _snapshot) -> None:
        # fired from the provider after every OpenAI reply; the ring is UI
        # state, so render it on the page loop
        with contextlib.suppress(Exception):
            self.page.run_task(self._render_openai_usage, True)

    async def _render_openai_usage(self, from_reply: bool = False) -> None:
        dash = getattr(self, "view_dashboard", None)
        if dash is None:
            return
        if not self._active_translator_is_openai():
            with contextlib.suppress(Exception):
                dash.set_translator_meter(None)
            return
        from puripuly_heart.providers.llm.openai_chat import USAGE
        from puripuly_heart.ui.i18n import t
        from puripuly_heart.ui.usage_meter import openai_meter_details

        if from_reply:
            # throttled to once a minute inside; keeps the balance current
            with contextlib.suppress(Exception):
                await self.controller.refresh_openai_balance()
        settings = getattr(self.controller, "settings", None)
        budget = float(getattr(getattr(settings, "openai", None), "weekly_budget_usd", 0.0) or 0.0)
        snap = USAGE.snapshot()
        view = openai_meter_details(snap, budget)
        details = list(view.lines)
        if details and not budget and snap.credit_available is None:
            details.append(t("dashboard.usage.budget_hint"))
        with contextlib.suppress(Exception):
            # always up while ChatGPT translates, "--" until a number exists
            dash.set_translator_meter(view.fraction, view.caption, view.tone, show_unknown=True)
        with contextlib.suppress(Exception):
            dash.set_translator_usage("\n".join(details) if details else None)

    def _current_translator_model_value(self) -> str:
        """Live translation model value from settings (so the picker highlight is accurate)."""
        settings = getattr(self.controller, "settings", None)
        if settings is None:
            return ""
        model_val = getattr(getattr(settings, "translation", None), "model", None)
        if model_val is None:
            return ""
        return getattr(model_val, "value", None) or str(model_val)

    def _on_request_deepl_usage_refresh(self) -> None:
        try:
            self.page.run_task(self._refresh_deepl_usage_display)
        except Exception:
            logger.exception("Failed to refresh DeepL usage")

    async def _refresh_deepl_usage_display(self) -> None:
        dash = getattr(self, "view_dashboard", None)
        if dash is None:
            return
        set_usage = getattr(dash, "set_translator_usage", None)
        if not callable(set_usage):
            return
        if self._active_translator_is_openai():
            with contextlib.suppress(Exception):
                await self.controller.refresh_openai_balance()
            await self._render_openai_usage()
            return
        with contextlib.suppress(Exception):
            dash.set_translator_meter(None)
        # Only the DeepL translator exposes usage; clear it for anything else
        # (e.g. local Qwen STT on MIC/PEER has no API usage to show).
        if not self._active_translator_is_deepl():
            set_usage(None)
            return
        result = await self.controller.fetch_deepl_usage()
        from puripuly_heart.ui.i18n import t
        if result is None:
            set_usage(t("dashboard.deepl.usage.unavailable"))
            return
        used, limit = result
        if limit >= 1_000_000_000:
            # DeepL Pro / pay-as-you-go reports a 1,000,000,000 sentinel "no cap" limit.
            set_usage(t("dashboard.deepl.usage.nocap", used=f"{used:,}"))
        else:
            remaining = max(0, limit - used)
            set_usage(t(
                "dashboard.deepl.usage.capped",
                used=f"{used:,}", limit=f"{limit:,}", remaining=f"{remaining:,}",
            ))

    def _on_transliteration_change(
        self,
        show_pinyin: bool,
        send_pinyin: bool,
        show_romaji: bool,
        send_romaji: bool,
        show_latin: bool = False,
        send_latin: bool = False,
    ) -> None:
        import copy
        async def _task():
            settings = self.controller.settings
            if settings is None:
                return
            updated = copy.deepcopy(settings)
            updated.ui.show_pinyin = show_pinyin
            updated.ui.send_pinyin = send_pinyin
            updated.ui.show_romaji = show_romaji
            updated.ui.send_romaji = send_romaji
            updated.ui.show_latin = show_latin
            updated.ui.send_latin = send_latin
            await self.controller.apply_settings(updated)
        self._queue_settings_mutation_task(_task)

    def _on_pinyin_word_grouping_change(self, value: bool) -> None:
        import copy
        # Apply immediately so the very next transliteration uses the new mode.
        with contextlib.suppress(Exception):
            from puripuly_heart.core.transliteration import set_pinyin_word_grouping
            set_pinyin_word_grouping(bool(value))
        async def _task():
            settings = self.controller.settings
            if settings is None:
                return
            updated = copy.deepcopy(settings)
            updated.ui.pinyin_word_grouping = bool(value)
            await self.controller.apply_settings(updated)
        self._queue_settings_mutation_task(_task)

    def _on_chat_log_format_change(self, fmt: str) -> None:
        # The dashboard already renders new entries with the new format;
        # just persist it.
        import copy
        async def _task():
            settings = self.controller.settings
            if settings is None:
                return
            updated = copy.deepcopy(settings)
            updated.ui.chat_log_format = str(fmt)
            await self.controller.apply_settings(updated)
        self._queue_settings_mutation_task(_task)

    def _on_chat_reading_flag_change(self, field: str, value: bool) -> None:
        # Per-language chat reading lines (r284). The dashboard already renders
        # new entries with the toggled flag; just persist it.
        if field not in {
            "chat_show_pinyin",
            "chat_show_romaji",
            "chat_show_romaja",
            "chat_show_latin",
        }:
            return
        import copy
        async def _task():
            settings = self.controller.settings
            if settings is None:
                return
            updated = copy.deepcopy(settings)
            setattr(updated.ui, field, bool(value))
            await self.controller.apply_settings(updated)
        self._queue_settings_mutation_task(_task)

    def _on_auto_detect_ignore_own_change(self, value: bool) -> None:
        import copy
        async def _task():
            settings = self.controller.settings
            if settings is None:
                return
            updated = copy.deepcopy(settings)
            updated.languages.auto_detect_ignore_own = bool(value)
            await self.controller.apply_settings(updated)
        self._queue_settings_mutation_task(_task)

    def _on_ignore_fillers_change(self, value: bool) -> None:
        import copy
        async def _task():
            settings = self.controller.settings
            if settings is None:
                return
            updated = copy.deepcopy(settings)
            updated.languages.ignore_fillers = bool(value)
            await self.controller.apply_settings(updated)
        self._queue_settings_mutation_task(_task)

    def _on_auto_detect_voice_change(self, value: bool) -> None:
        import copy
        async def _task():
            settings = self.controller.settings
            if settings is None:
                return
            updated = copy.deepcopy(settings)
            updated.languages.auto_detect_peer_voice = bool(value)
            await self.controller.apply_settings(updated)
        self._queue_settings_mutation_task(_task)

    def _on_separate_target_pref_change(self, code: str) -> None:
        """Persist the separate-mode target pick so it survives restarts."""
        import copy
        async def _task():
            settings = self.controller.settings
            if settings is None:
                return
            updated = copy.deepcopy(settings)
            updated.languages.separate_target_language = str(code)
            await self.controller.apply_settings(updated)
        self._queue_settings_mutation_task(_task)

    def _on_separate_text_translation_change(self, value: bool) -> None:
        """Gear-menu pill: ON = separate Text Translation box (unified OFF).
        Swap the layout immediately — on_settings_changed only fires from the
        Settings VIEW, so apply_settings alone would persist without any
        visible change until restart."""
        with contextlib.suppress(Exception):
            self.view_dashboard.set_unified_translation(not bool(value))
        import copy
        async def _task():
            settings = self.controller.settings
            if settings is None:
                return
            updated = copy.deepcopy(settings)
            updated.ui.unified_translation_ui = not bool(value)
            await self.controller.apply_settings(updated)
            # Keep the Settings page row in sync if it's already built.
            with contextlib.suppress(Exception):
                view = getattr(self, "view_settings", None)
                txt = getattr(view, "_separate_text_text", None)
                if txt is not None:
                    from puripuly_heart.ui.i18n import t as _t
                    txt.content.value = _t(
                        "settings.option.on" if value else "settings.option.off")
                    if view.page:
                        txt.update()
                if getattr(view, "_settings", None) is not None:
                    view._settings.ui.unified_translation_ui = not bool(value)
        self._queue_settings_mutation_task(_task)

    # fmt id -> (include_source, send_reading, reading_only)
    _CHATBOX_FMT_FLAGS = {
        "orig_trans":      (True,  False, False),
        "orig_read_trans": (True,  True,  False),
        "read_trans":      (False, True,  False),
        "read_only":       (False, True,  True),
        "trans_only":      (False, False, False),
    }

    def _on_chatbox_format_change(self, fmt: str) -> None:
        import copy
        inc, read, ronly = self._CHATBOX_FMT_FLAGS.get(fmt, (True, False, False))
        # Apply to the live hub immediately so the next message uses the new format.
        with contextlib.suppress(Exception):
            hub = self.controller.hub
            hub.chatbox_include_source = inc
            hub.chatbox_reading_only = ronly
            hub.send_pinyin = hub.send_romaji = hub.send_latin = read
        async def _task():
            settings = self.controller.settings
            if settings is None:
                return
            updated = copy.deepcopy(settings)
            updated.osc.chatbox_include_source = inc
            updated.ui.send_pinyin = updated.ui.send_romaji = updated.ui.send_latin = read
            updated.ui.chatbox_reading_only = ronly
            await self.controller.apply_settings(updated)
        self._queue_settings_mutation_task(_task)

    def _on_translator_change(self, model_value: str) -> None:
        try:
            from puripuly_heart.config.settings import TranslationModel
            from puripuly_heart.ui.views.settings import _TRANSLATION_MODEL_LABEL_KEYS
            from puripuly_heart.ui.i18n import t
            import copy

            matched = None
            for m in TranslationModel:
                if m.value == model_value:
                    matched = m
                    break
            if matched is None:
                return

            current_settings = self.controller.settings
            updated = copy.deepcopy(current_settings)
            old_model = ""
            with contextlib.suppress(Exception):
                old_model = str(getattr(current_settings.translation.model, "value",
                                        current_settings.translation.model))
            updated.translation.model = matched.value
            from puripuly_heart.config.settings import materialize_translation_settings
            materialize_translation_settings(updated)
            # Dashboard translator switches were previously unlogged, which made
            # "it changed to X on its own" reports impossible to trace.
            with contextlib.suppress(Exception):
                self.controller.log_basic(
                    f"[Settings] Translator changed via dashboard: "
                    f"{old_model or '?'} -> {matched.value}"
                )

            async def _task():
                await self.controller.apply_settings(updated)
                await self.controller.apply_providers(force_rebuild_llm=True)
                # The settings page displays a DRAFT deep-copied when it was
                # last edited — without dropping it here, the Translation row
                # kept showing the OLD model (e.g. "DeepL") after a dashboard
                # switch to DeepSeek. Only safe when the user has no unsaved
                # provider edits pending on the settings page.
                sv = getattr(self, "view_settings", None)
                if sv is not None and not getattr(sv, "has_provider_changes", False):
                    sv._provider_settings_draft = None
                    # The key fields below follow the settings page's own
                    # copy; without replacing it they kept showing the OLD
                    # translator's key (e.g. DeepL after a switch to GPT).
                    if getattr(self.controller, "settings", None) is not None:
                        sv._settings = self.controller.settings
                    with contextlib.suppress(Exception):
                        sv._sync_translation_selection_controls(self.controller.settings)
                        sv._update_api_visibility()
                # usage ring/tooltip for the NEW translator (the immediate
                # refresh below still sees the old settings)
                with contextlib.suppress(Exception):
                    await self._refresh_deepl_usage_display()

            self._queue_settings_mutation_task(_task)

            # Sync label immediately
            dash = getattr(self, "view_dashboard", None)
            if dash is not None and matched in _TRANSLATION_MODEL_LABEL_KEYS:
                dash.set_translator_label(t(_TRANSLATION_MODEL_LABEL_KEYS[matched]), model_value=matched.value)
            # Refresh the DeepL usage strip (shows/hides depending on the new model)
            try:
                self.page.run_task(self._refresh_deepl_usage_display)
            except Exception:
                pass
        except Exception:
            pass

    def _on_request_stt_download(self) -> None:
        # NOTE: Flet dispatches on_click on a UI handler thread, not the asyncio
        # event-loop thread. _start_local_stt_download calls asyncio.create_task,
        # which requires a running loop in the current thread — so it must be run
        # via page.run_task (same mechanism every other dashboard action uses),
        # otherwise it raises "no running event loop" and the button does nothing.
        async def _task():
            start = getattr(self.controller, "_start_local_stt_download", None)
            if callable(start):
                start(origin="manual_notice_btn")

        try:
            self.page.run_task(_task)
        except Exception:
            logger.exception("Failed to start local STT model download")

    def _open_changelog_dialog(self, _e=None) -> None:
        """What's-new dialog: the packaged dated changelog, newest first."""
        from puripuly_heart.ui.views.about import _load_changelog_entries

        entries = _load_changelog_entries()
        body: list = []
        if not entries:
            body.append(ft.Text(t("update.changelog.unavailable"), size=12, color="#8a8d91"))
        for title, bullets in entries:
            body.append(ft.Text(title, size=13, weight=ft.FontWeight.W_600, color="#48a495"))
            for bullet in bullets:
                body.append(ft.Text(f"•  {bullet}", size=12, no_wrap=False))
            body.append(ft.Container(height=6))
        dialog = ft.AlertDialog(
            title=ft.Text(t("update.whatsnew"), size=16),
            content=ft.Container(
                content=ft.Column(body, scroll=ft.ScrollMode.AUTO, spacing=4, tight=True),
                width=480,
                height=420,
            ),
        )
        dialog.actions = [
            ft.TextButton(t("update.whatsnew.close"), on_click=lambda _: self.page.close(dialog))
        ]
        with contextlib.suppress(Exception):
            self.page.open(dialog)

    def _on_toolbar_update_click(self, _e) -> None:
        """Top-nav update button: check when idle, download when available,
        restart when staged. The pill label reports the outcome, no snackbar."""
        from puripuly_heart.ui.update_flow import get_update_flow

        flow = get_update_flow()
        if flow.state in ("idle", "uptodate", "error"):
            self.page.run_task(flow.check)
        elif flow.state == "available":
            flow.auto_initiated = False
            self.page.run_task(flow.download)
        elif flow.state == "ready":
            if flow.launch_restart():
                window = self.page.window
                try:
                    window.close()
                except Exception:
                    destroy = getattr(window, "destroy", None)
                    if callable(destroy):
                        destroy()

    def _on_dashboard_stt_provider_change(self, provider_value: str) -> None:
        try:
            import copy
            from puripuly_heart.config.settings import STTProviderName
            from puripuly_heart.ui.i18n import provider_label
            current = self.controller.settings
            if current is None:
                return
            updated = copy.deepcopy(current)
            updated.provider.stt = STTProviderName(provider_value)
            _langs = updated.languages
            if 0 <= _langs.active_preset < len(_langs.presets):
                _langs.presets[_langs.active_preset].stt_provider = provider_value
            # Update label immediately so UI reflects the change
            dash = getattr(self, "view_dashboard", None)
            if dash is not None:
                set_fn = getattr(dash, "set_stt_provider_label", None)
                if callable(set_fn):
                    set_fn(provider_label(provider_value), provider_value)
            try:
                sync_fn = getattr(self.view_settings, "sync_stt_provider_label", None)
                if callable(sync_fn):
                    sync_fn(provider_value)
            except Exception:
                pass

            async def _task():
                await self.controller.apply_settings(updated)
                await self.controller.apply_providers()

            self._queue_settings_mutation_task(_task)
        except Exception:
            pass

    def _on_dashboard_peer_stt_provider_change(self, provider_value: str) -> None:
        try:
            import copy
            from puripuly_heart.config.settings import STTProviderName
            from puripuly_heart.ui.i18n import provider_label
            current = self.controller.settings
            if current is None:
                return
            updated = copy.deepcopy(current)
            updated.provider.peer_stt = STTProviderName(provider_value)
            _langs = updated.languages
            if 0 <= _langs.active_preset < len(_langs.presets):
                _langs.presets[_langs.active_preset].peer_stt_provider = provider_value
            # Update the PEER row label immediately, like the MIC handler does —
            # without this the runtime switched providers while the row kept
            # showing (and the picker kept highlighting) the old one.
            dash = getattr(self, "view_dashboard", None)
            if dash is not None:
                set_fn = getattr(dash, "set_peer_stt_provider_label", None)
                if callable(set_fn):
                    set_fn(provider_label(provider_value), provider_value)

            async def _task():
                await self.controller.apply_settings(updated)
                await self.controller.apply_providers()
                with contextlib.suppress(Exception):
                    view = getattr(self, "view_settings", None)
                    if getattr(view, "_settings", None) is not None:
                        view._settings.provider.peer_stt = STTProviderName(provider_value)
                        view._sync_overlay_controls()

            self._queue_settings_mutation_task(_task)
        except Exception:
            pass

    def _on_start_microphone_test(self) -> None:
        async def _task():
            dialog = self._get_microphone_test_dialog()
            dialog.reset()
            dialog.open()
            start_microphone_test = self.controller.start_microphone_test
            if _callable_accepts_keyword(start_microphone_test, "meter_callback"):
                start_result = start_microphone_test(meter_callback=dialog.set_level)
            else:
                start_result = start_microphone_test()
            started = await start_result if inspect.isawaitable(start_result) else start_result
            if not started:
                dialog.show_failure()
                return

        self._queue_settings_mutation_task(_task)

    def _on_stop_microphone_test(self) -> None:
        async def _task() -> None:
            stop_microphone_test = getattr(self.controller, "stop_microphone_test", None)
            if callable(stop_microphone_test):
                result = stop_microphone_test()
                if inspect.isawaitable(result):
                    await result
            self._close_microphone_test_dialog()

        self._queue_settings_mutation_task(_task)

    def _get_microphone_test_dialog(self) -> MicrophoneTestDialog:
        dialog = getattr(self, "_microphone_test_dialog", None)
        if dialog is None:
            dialog = MicrophoneTestDialog(
                self.page,
                on_close=self._on_microphone_test_dialog_dismiss,
                on_record=self._on_microphone_test_record,
                on_play=self._on_microphone_test_play,
                on_stop=self._on_microphone_test_stop,
            )
            self._microphone_test_dialog = dialog
        return dialog

    def _on_microphone_test_record(self) -> None:
        dialog = getattr(self, "_microphone_test_dialog", None)
        start = getattr(self.controller, "start_microphone_test_recording", None)
        if dialog is None or not callable(start):
            return

        def _done(seconds: float) -> None:
            # fired from the capture loop - repaint on the page loop
            async def _paint() -> None:
                dialog.set_recorded(seconds)

            with contextlib.suppress(Exception):
                self.page.run_task(_paint)

        if start(5.0, on_done=_done):
            dialog.set_recording()

    def _on_microphone_test_stop(self) -> None:
        # recording: the done callback repaints with what was captured;
        # playback: the play task's finally block resets the dialog
        stop_rec = getattr(self.controller, "stop_microphone_test_recording", None)
        stop_play = getattr(self.controller, "stop_microphone_test_playback", None)
        stopped = False
        if callable(stop_rec):
            with contextlib.suppress(Exception):
                recorder = getattr(self.controller, "_microphone_test_recorder", None)
                if recorder is not None and recorder.recording:
                    stop_rec()
                    stopped = True
        if not stopped and callable(stop_play):
            with contextlib.suppress(Exception):
                stop_play()

    def _on_microphone_test_play(self) -> None:
        dialog = getattr(self, "_microphone_test_dialog", None)
        play = getattr(self.controller, "play_microphone_test_recording", None)
        if dialog is None or not callable(play):
            return

        async def _task() -> None:
            dialog.set_playing(True)
            try:
                await play()
            finally:
                dialog.set_playing(False)

        with contextlib.suppress(Exception):
            self.page.run_task(_task)

    def _close_microphone_test_dialog(self) -> None:
        dialog = getattr(self, "_microphone_test_dialog", None)
        if dialog is None:
            return
        dialog.close(notify=False)
        dialog.reset()

    def _on_microphone_test_dialog_dismiss(self) -> None:
        self._on_stop_microphone_test()

    def _sync_microphone_test_dialog_if_inactive(self) -> None:
        controller = getattr(self, "controller", None)
        if bool(getattr(controller, "microphone_test_active", False)):
            return
        self._close_microphone_test_dialog()

    def _on_prompt_apply_settings(self, settings) -> None:
        async def _task():
            merged_settings = self.controller.merge_settings_tab_apply_with_current_languages(
                settings
            )
            await self.controller.apply_settings(merged_settings)

        self._queue_settings_mutation_task(_task)

    def _on_toggle_ocr(self, enabled: bool) -> bool:
        """OCR toggle with module-aware onboarding: when no OCR engine exists
        (installer box unticked / zip-slim install), offer the one-time module
        download instead of failing silently."""
        from puripuly_heart.ocr.manager import ocr_engine_available

        if enabled and not ocr_engine_available():
            # Revert the pill's optimistic flip; it lights up for real once
            # the module is installed and OCR starts.
            dash = getattr(self, "view_dashboard", None)
            if dash is not None:
                with contextlib.suppress(Exception):
                    dash.set_ocr_on(False)
            self._prompt_ocr_module_download()
            return False
        _ok = self._ocr_manager.toggle(enabled)
        # r515: the clipboard-paste path needs to know whether the OCR module
        # is up (it is what reads the image).
        with contextlib.suppress(Exception):
            self.view_dashboard._ocr_running = bool(enabled and _ok)
        return _ok

    def _prompt_ocr_module_download(self) -> None:
        from puripuly_heart.ui.i18n import t

        progress_bar = ft.ProgressBar(value=0, width=360)
        progress_text = ft.Text("", size=12, color="#9a9da1")
        body = ft.Column(
            [ft.Text(t("ocr_module.body"), size=13)],
            tight=True,
            width=420,
        )
        dlg = ft.AlertDialog(
            modal=True,
            title=ft.Text(t("ocr_module.title")),
            content=body,
        )

        def _close(_e=None) -> None:
            dlg.open = False
            with contextlib.suppress(Exception):
                self.page.update()

        def _start_download(_e=None) -> None:
            dlg.actions = []
            body.controls = [
                ft.Text(t("ocr_module.downloading"), size=13),
                progress_bar,
                progress_text,
            ]
            with contextlib.suppress(Exception):
                self.page.update()

            async def _task() -> None:
                from puripuly_heart.core.ocr_module import download_and_install_module

                loop = __import__("asyncio").get_running_loop()

                def _progress(frac: float) -> None:
                    def _apply() -> None:
                        progress_bar.value = frac
                        progress_text.value = f"{int(frac * 100)}%"
                        with contextlib.suppress(Exception):
                            progress_bar.update()
                            progress_text.update()

                    loop.call_soon_threadsafe(_apply)

                try:
                    await download_and_install_module(_progress)
                except Exception as exc:
                    logger.warning("OCR module download failed: %s", exc)
                    body.controls = [ft.Text(
                        t("ocr_module.failed"), size=13, color="#e88a8a")]
                    dlg.actions = [ft.TextButton(t("ocr_module.close"), on_click=_close)]
                    with contextlib.suppress(Exception):
                        self.page.update()
                    return
                _close()
                # Module installed — turn OCR on for real and light the pill.
                started = self._ocr_manager.toggle(True)
                dash = getattr(self, "view_dashboard", None)
                if started and dash is not None:
                    with contextlib.suppress(Exception):
                        dash.set_ocr_on(True)

            self.page.run_task(_task)

        dlg.actions = [
            ft.TextButton(t("ocr_module.cancel"), on_click=_close),
            ft.TextButton(t("ocr_module.download"), on_click=_start_download),
        ]
        self.page.overlay.append(dlg)
        dlg.open = True
        with contextlib.suppress(Exception):
            self.page.update()

    def _on_module_action(self, module: str, action: str) -> None:
        """Modules section in Settings: install/uninstall for OCR and Steam."""
        if module == "ocr":
            if action == "install":
                self._prompt_ocr_module_download()
            else:
                self._on_ocr_remove_module()
            return
        if action == "remove":
            self._steam_module_remove_prompt()
        else:
            self._steam_module_install_prompt()

    def _refresh_modules_card(self) -> None:
        sv = getattr(self, "view_settings", None)
        if sv is not None:
            with contextlib.suppress(Exception):
                sv.refresh_modules_status()
                self.page.update()

    def _steam_module_remove_prompt(self) -> None:
        from puripuly_heart.ui.i18n import t

        from puripuly_heart.core import steam_module
        mb = steam_module.size_bytes() // (1024 * 1024)
        dlg = ft.AlertDialog(
            modal=True,
            title=ft.Text(t("settings.module.steam_remove_title")),
            content=ft.Text(t("settings.module.steam_remove_body", mb=str(mb)),
                            size=13, width=420),
        )

        def _close(_e=None) -> None:
            dlg.open = False
            with contextlib.suppress(Exception):
                self.page.update()

        def _confirm(_e=None) -> None:
            async def _task() -> None:
                import asyncio as _aio
                freed = await _aio.to_thread(steam_module.uninstall)
                dash = getattr(self, "view_dashboard", None)
                if dash is not None:
                    with contextlib.suppress(Exception):
                        dash._select_chat_tab("vrc")
                        dash._tab_steam.visible = False
                dlg.content = ft.Text(
                    t("settings.module.steam_removed",
                      mb=str(max(1, freed // (1024 * 1024)))), size=13, width=420)
                dlg.actions = [ft.TextButton(t("ocr_module.close"), on_click=_close)]
                self._refresh_modules_card()
                with contextlib.suppress(Exception):
                    self.page.update()

            dlg.actions = []
            with contextlib.suppress(Exception):
                self.page.update()
            self.page.run_task(_task)

        dlg.actions = [
            ft.TextButton(t("ocr_module.cancel"), on_click=_close),
            ft.TextButton(t("settings.module.remove"), on_click=_confirm),
        ]
        self.page.overlay.append(dlg)
        dlg.open = True
        with contextlib.suppress(Exception):
            self.page.update()

    def _steam_module_install_prompt(self) -> None:
        from puripuly_heart.ui.i18n import t

        from puripuly_heart.core import steam_module
        body = ft.Text(t("settings.module.steam_installing_env"), size=13, width=420)
        prog = ft.ProgressRing(width=20, height=20, stroke_width=2)
        dlg = ft.AlertDialog(
            modal=True,
            title=ft.Text(t("settings.module.steam")),
            content=ft.Row([prog, body], spacing=12),
        )

        def _close(_e=None) -> None:
            dlg.open = False
            with contextlib.suppress(Exception):
                self.page.update()

        stage_box = {"stage": "env"}

        async def _task() -> None:
            import asyncio as _aio

            async def _poll() -> None:
                keys = {"env": "settings.module.steam_installing_env",
                        "deps": "settings.module.steam_installing_deps",
                        "files": "settings.module.steam_installing_files"}
                while stage_box["stage"] not in ("done", "error"):
                    body.value = t(keys.get(stage_box["stage"],
                                            "settings.module.steam_installing_env"))
                    with contextlib.suppress(Exception):
                        body.update()
                    await _aio.sleep(0.4)

            poller = _aio.ensure_future(_poll())
            try:
                await _aio.to_thread(
                    steam_module.install,
                    lambda st: stage_box.__setitem__("stage", st))
                stage_box["stage"] = "done"
                dlg.content = ft.Text(
                    t("settings.module.steam_installed_restart"),
                    size=13, width=420)
            except Exception as exc:
                stage_box["stage"] = "error"
                msg = str(exc)
                if "no-python" in msg:
                    text = t("settings.module.steam_needs_python")
                else:
                    text = t("settings.module.install_failed", err=msg[:160])
                dlg.content = ft.Text(text, size=13, width=420)
            finally:
                poller.cancel()
            dlg.actions = [ft.TextButton(t("ocr_module.close"), on_click=_close)]
            self._refresh_modules_card()
            with contextlib.suppress(Exception):
                self.page.update()

        dlg.actions = []
        self.page.overlay.append(dlg)
        dlg.open = True
        with contextlib.suppress(Exception):
            self.page.update()
        self.page.run_task(_task)

    def _on_ocr_remove_module(self) -> None:
        """Confirm-and-remove for the OCR module (frees ~340 MB on disk).
        Reacquisition is the normal download dialog on the next OCR use."""
        from puripuly_heart.ui.i18n import t

        dlg = ft.AlertDialog(
            modal=True,
            title=ft.Text(t("ocr_module.remove.title")),
            content=ft.Text(t("ocr_module.remove.body"), size=13, width=420),
        )

        def _close(_e=None) -> None:
            dlg.open = False
            with contextlib.suppress(Exception):
                self.page.update()

        def _confirm(_e=None) -> None:
            async def _task() -> None:
                import os as _os

                from puripuly_heart.core.ocr_module import remove_ocr_engine_dirs
                from puripuly_heart.ocr.manager import _packaged_ocr_exe

                with contextlib.suppress(Exception):
                    self._ocr_manager.toggle(False)
                dash = getattr(self, "view_dashboard", None)
                if dash is not None:
                    with contextlib.suppress(Exception):
                        dash.set_ocr_on(False)
                await __import__("asyncio").sleep(0.8)  # let the overlay exit
                bundled_dir = _os.path.dirname(_os.path.dirname(_packaged_ocr_exe()))
                freed = await __import__("asyncio").to_thread(
                    remove_ocr_engine_dirs, bundled_dir)
                dlg.content = ft.Text(
                    t("ocr_module.remove.done").replace(
                        "{mb}", str(max(1, freed // (1024 * 1024)))),
                    size=13, width=420)
                dlg.actions = [ft.TextButton(t("ocr_module.close"), on_click=_close)]
                with contextlib.suppress(Exception):
                    self.page.update()

            dlg.actions = []
            with contextlib.suppress(Exception):
                self.page.update()
            self.page.run_task(_task)

        dlg.actions = [
            ft.TextButton(t("ocr_module.cancel"), on_click=_close),
            ft.TextButton(t("ocr_module.remove.confirm"), on_click=_confirm),
        ]
        self.page.overlay.append(dlg)
        dlg.open = True
        with contextlib.suppress(Exception):
            self.page.update()

    def _on_send_custom_api_request(
        self, system_prompt: str, text: str, push_to_vrchat: bool = False
    ) -> None:
        """API Requests view composer: hand-send a custom prompt/text to the
        ACTIVE translation provider and show the raw response in the view."""

        async def _task() -> None:
            # The r269 tab move left this pointing at view_logs — every send
            # crashed with AttributeError before reaching the provider.
            view = self.view_api_requests
            hub = getattr(self.controller, "hub", None)
            llm = getattr(hub, "llm", None) if hub is not None else None
            if llm is None:
                view.append_api_response("none", t("dashboard.no_provider_active"))
                return
            from uuid import uuid4

            inner = getattr(llm, "inner", None)
            provider = type(inner if inner is not None else llm).__name__
            # Use the SAME target resolution as real requests (the dashboard's
            # Target language). The old settings-attr read silently failed and
            # sent an empty target -> DeepL "target_lang field is required".
            target = ""
            with contextlib.suppress(Exception):
                target = hub._target_language_for(hub.self_runtime)
            if not target:
                with contextlib.suppress(Exception):
                    target = self.controller.settings.target_language
            if not target:
                target = "en"
            view.append_api_request({
                "provider": provider,
                "stage": "manual",
                "source_language": "",
                "target_language": target,
                "text": text,
                "context": "",
                "system_prompt": system_prompt,
                "prompt_sent": bool(getattr(inner if inner is not None else llm,
                                            "USES_SYSTEM_PROMPT", True)),
            })
            try:
                utterance_id = uuid4()
                translation = await llm.translate(
                    utterance_id=utterance_id,
                    text=text,
                    system_prompt=system_prompt,
                    source_language="",
                    target_language=target,
                    context="",
                )
                view.append_api_response(provider, translation.text)
                if push_to_vrchat and hub is not None:
                    # Same chatbox pipeline as a dashboard message.
                    with contextlib.suppress(Exception):
                        await hub._enqueue_osc(
                            utterance_id,
                            transcript_text=text,
                            translation_text=translation.text,
                        )
            except Exception as exc:
                view.append_api_response(provider, f"ERROR: {exc}")

        try:
            self.page.run_task(_task)
        except Exception:
            logger.exception("Failed to run custom API request")

    def _on_runtime_logging_mode_change(self, mode: str) -> None:
        self.controller.set_runtime_logging_mode(mode)
        self.view_logs.set_runtime_logging_mode(self.controller.runtime_logging_mode)

    def _on_providers_changed(self) -> None:
        pending_settings = None
        view_settings = getattr(self, "view_settings", None)
        consume_provider_apply_settings = getattr(
            view_settings,
            "consume_provider_apply_settings",
            None,
        )
        if callable(consume_provider_apply_settings) and getattr(
            view_settings,
            "has_provider_changes",
            False,
        ):
            pending_settings = consume_provider_apply_settings()
            view_settings.has_provider_changes = False

        async def _task():
            if pending_settings is None:
                await self.controller.apply_providers()
            else:
                await self.controller.apply_providers(pending_settings)
            # Mirror the applied model onto the dashboard TRANS sublabel — it
            # only updated via the dashboard's own picker, so a model changed
            # in the cog Settings kept showing the OLD name (e.g. "Bing")
            # until the user re-picked it on the dashboard.
            self._sync_dashboard_translator_label()

        self._queue_settings_mutation_task(_task)

    def _sync_dashboard_translator_label(self) -> None:
        # Single renderer: _sync_translator_label carries the fallback-suffix
        # logic, so every path shows "model → Bing" consistently.
        with contextlib.suppress(Exception):
            self._sync_translator_label(self.controller.settings)

    def _on_local_llm_secret_changed(self) -> None:
        async def _task():
            settings = getattr(self.controller, "settings", None)
            if settings is None or settings.provider.llm != LLMProviderName.LOCAL_LLM:
                return
            await self.controller.apply_providers(force_rebuild_llm=True)

        self._queue_settings_mutation_task(_task)

    def _on_request_openrouter_pkce(
        self,
        target_settings: AppSettings,
        *,
        launch_source: str = "settings",
    ) -> None:
        if getattr(self, "_openrouter_pkce_request_active", False):
            reopen_authorization_url = getattr(
                self.controller,
                "reopen_openrouter_pkce_authorization_url",
                None,
            )
            if callable(reopen_authorization_url):
                reopen_authorization_url()
            return
        self._openrouter_pkce_request_active = True

        async def _task() -> None:
            try:
                ok = await self.controller.connect_openrouter_via_pkce(
                    target_settings=target_settings,
                    launch_source=launch_source,
                )
                if ok:
                    refresh_after_openrouter_pkce_success = getattr(
                        self.view_settings,
                        "refresh_after_openrouter_pkce_success",
                        None,
                    )
                    if callable(refresh_after_openrouter_pkce_success):
                        refresh_after_openrouter_pkce_success(
                            self.controller.settings,
                            config_path=self.controller.config_path,
                        )
                    else:
                        self.view_settings.load_from_settings(
                            self.controller.settings,
                            config_path=self.controller.config_path,
                            preserve_custom_vocab_draft=True,
                        )
                    self._show_snackbar(t("openrouter.pkce.connected"), COLOR_SUCCESS)
            finally:
                self._openrouter_pkce_request_active = False

        self._queue_settings_mutation_task(_task)

    def _close_discord_managed_auth_dialog(self) -> None:
        dialog = getattr(self, "_discord_managed_auth_dialog", None)
        close = getattr(dialog, "close", None)
        if callable(close):
            close()

    def show_discord_managed_auth_dialog(self, preview: bool = False) -> None:
        if not preview:
            self._mark_launch_high_priority_feedback_shown("auth_required")
        if preview:
            on_continue = self._close_discord_managed_auth_dialog
            on_byok = self._close_discord_managed_auth_dialog
            on_close = self._close_discord_managed_auth_dialog
            on_reopen_browser = self._close_discord_managed_auth_dialog
            on_cancel = self._close_discord_managed_auth_dialog
        else:
            on_continue = self._start_discord_managed_auth
            on_byok = self._on_discord_managed_auth_byok
            on_close = self._close_discord_managed_auth_dialog
            on_reopen_browser = (
                self._reopen_discord_managed_auth_browser
                if self._supports_discord_managed_auth_reopen()
                else None
            )
            on_cancel = self._cancel_discord_managed_auth

        dialog = DiscordManagedAuthDialog(
            self.page,
            on_continue=on_continue,
            on_byok=on_byok,
            on_close=on_close,
            on_reopen_browser=on_reopen_browser,
            on_cancel=on_cancel,
        )
        self._discord_managed_auth_dialog = dialog
        dialog.open()

    def _run_optional_discord_auth_controller_hook(self, hook_name: str) -> None:
        controller = getattr(self, "controller", None)
        hook = getattr(controller, hook_name, None)
        if not callable(hook):
            return
        result = hook()
        if inspect.isawaitable(result):

            async def _task() -> None:
                await result

            self.page.run_task(_task)

    def _supports_discord_managed_auth_reopen(self) -> bool:
        controller = getattr(self, "controller", None)
        reopen = getattr(controller, "reopen_discord_managed_auth_browser", None)
        return callable(reopen)

    def _next_discord_managed_auth_generation(self) -> int:
        generation = int(getattr(self, "_discord_managed_auth_generation", 0)) + 1
        self._discord_managed_auth_generation = generation
        self._discord_managed_auth_cancelled = False
        return generation

    def _is_current_discord_managed_auth_generation(self, generation: int) -> bool:
        return bool(
            generation == getattr(self, "_discord_managed_auth_generation", None)
            and not getattr(self, "_discord_managed_auth_cancelled", False)
        )

    def _translation_enable_succeeded(self, controller: object, result: object) -> bool:
        if result is False:
            return False
        hub = getattr(controller, "hub", None)
        if hub is not None:
            return bool(
                getattr(hub, "llm", None) is not None and getattr(hub, "translation_enabled", False)
            )
        return result is True

    def _start_discord_managed_auth(self) -> None:
        dialog = getattr(self, "_discord_managed_auth_dialog", None)
        raw_referral_id = getattr(dialog, "referral_id", "")
        referral_id = (
            raw_referral_id if isinstance(raw_referral_id, str) and raw_referral_id else None
        )
        set_waiting = getattr(dialog, "set_waiting", None)
        if callable(set_waiting):
            set_waiting()
        generation = self._next_discord_managed_auth_generation()

        async def _task() -> None:
            controller = getattr(self, "controller", None)
            start_auth = getattr(controller, "start_discord_managed_auth_from_dialog", None)
            if not callable(start_auth):
                return

            def _mark_callback_received() -> None:
                self.mark_discord_managed_auth_callback_received(generation)

            try:
                ok = await start_auth(
                    on_callback_received=_mark_callback_received,
                    referral_id=referral_id,
                )
                if not ok or not self._is_current_discord_managed_auth_generation(generation):
                    return
                enable_translation = getattr(controller, "set_translation_enabled", None)
                if not callable(enable_translation):
                    return
                enable_result = await enable_translation(True)
                if not self._is_current_discord_managed_auth_generation(generation):
                    return
                if not self._translation_enable_succeeded(controller, enable_result):
                    return
            except asyncio.CancelledError:
                return
            except Exception:
                logger.exception("Discord managed auth task failed")
                return
            self._close_discord_managed_auth_dialog()
            self._show_snackbar(t("discord_auth.success"), COLOR_SUCCESS)
            if (
                getattr(controller, "last_discord_managed_auth_referral_bonus_applied", False)
                is True
            ):
                self._show_snackbar(t("discord_auth.referral_reward_applied"), COLOR_SUCCESS)
            self._set_dashboard_translation_visual_state(True)
            if self._is_current_discord_managed_auth_generation(generation):
                self._discord_managed_auth_task_handle = None

        self._discord_managed_auth_task_handle = self.page.run_task(_task)

    def mark_discord_managed_auth_callback_received(self, generation: int | None = None) -> None:
        if generation is not None and not self._is_current_discord_managed_auth_generation(
            generation
        ):
            return
        dialog = getattr(self, "_discord_managed_auth_dialog", None)
        if getattr(dialog, "is_open", True) is False:
            return
        if getattr(dialog, "is_waiting", True) is False:
            return
        set_callback_received = getattr(dialog, "set_callback_received", None)
        if callable(set_callback_received):
            set_callback_received()

    def _reopen_discord_managed_auth_browser(self) -> None:
        self._run_optional_discord_auth_controller_hook("reopen_discord_managed_auth_browser")

    def _cancel_discord_managed_auth(self) -> None:
        self._discord_managed_auth_cancelled = True
        task_handle = getattr(self, "_discord_managed_auth_task_handle", None)
        cancel = getattr(task_handle, "cancel", None)
        if callable(cancel):
            with contextlib.suppress(Exception):
                cancel()
        self._discord_managed_auth_task_handle = None
        self._close_discord_managed_auth_dialog()

    def _build_managed_openrouter_byok_target_settings(self) -> AppSettings | None:
        current_settings = getattr(getattr(self, "controller", None), "settings", None)
        if current_settings is None:
            return None
        if current_settings.provider.llm != LLMProviderName.OPENROUTER:
            return None
        if current_settings.openrouter.selected_source != OpenRouterCredentialSource.MANAGED:
            return None

        openrouter_model = None
        selection_alias = current_settings.openrouter.selection_alias
        if selection_alias is not None:
            try:
                profile = profile_for_alias(selection_alias.value)
            except KeyError:
                profile = None
            if profile is not None:
                openrouter_model = profile.openrouter_model
        if openrouter_model is None:
            openrouter_model = current_settings.openrouter.llm_model.value

        alias_value = get_openrouter_selection_alias_for_model_and_source(
            openrouter_model,
            OpenRouterCredentialSource.BYOK.value,
        )
        if alias_value is None:
            return None

        target_settings = copy.deepcopy(current_settings)
        target_settings.provider.llm = LLMProviderName.OPENROUTER
        target_settings.openrouter.selection_alias = OpenRouterSelectionAlias(alias_value)
        target_settings.openrouter.selected_source = OpenRouterCredentialSource.BYOK
        target_settings.openrouter.llm_model = OpenRouterLLMModel(openrouter_model)
        target_settings.openrouter.provider_routing = OpenRouterProviderRouting.DEFAULT
        target_settings.translation.connection = TranslationConnection.OPENROUTER
        target_settings.translation.connection_history[target_settings.translation.model.value] = (
            TranslationConnection.OPENROUTER
        )
        return target_settings

    def _build_founder_letter_target_settings(self) -> AppSettings | None:
        return self._build_managed_openrouter_byok_target_settings()

    def _on_discord_managed_auth_byok(self) -> None:
        target_settings = self._build_managed_openrouter_byok_target_settings()
        if target_settings is None:
            self._show_snackbar(t("openrouter.pkce.failed"), ft.Colors.ORANGE_700)
            return
        self._on_request_openrouter_pkce(target_settings, launch_source="discord_auth")

    def _on_founder_letter_connect(self) -> None:
        target_settings = self._build_founder_letter_target_settings()
        if target_settings is None:
            self._show_snackbar(t("openrouter.pkce.failed"), ft.Colors.ORANGE_700)
            return
        self._on_request_openrouter_pkce(target_settings, launch_source="letter")

    def _api_key_verification_matches_current_field(self, provider: str, key: str) -> bool:
        field_by_provider = {
            "deepgram": "_deepgram_key",
            "elevenlabs": "_elevenlabs_key",
            "soniox": "_soniox_key",
            "google": "_google_key",
            "openrouter": "_openrouter_key",
            "deepseek": "_deepseek_key",
            "openai": "_openai_key",
            "alibaba_beijing": "_alibaba_key_beijing",
            "alibaba_singapore": "_alibaba_key_singapore",
        }
        field_name = field_by_provider.get(provider)
        if field_name is None:
            return True

        field = getattr(getattr(self, "view_settings", None), field_name, None)
        if field is None:
            return True

        current_key = getattr(field, "value", None)
        if current_key is None:
            return True

        return current_key == key

    async def _startup_heal_key_verification(self) -> None:
        """Re-verify saved API keys whose persisted verified-flag is False.

        The dashboard translator/STT pickers grey providers out purely from the
        persisted api_key_verified flags, so a single past failed check (usually
        a network hiccup) greyed a perfectly good provider at every launch until
        the user visited the settings API page to trigger a re-check. Runs in
        the background at startup; only promotes False->True (never demotes a
        working flag on a transient failure)."""
        from puripuly_heart.app.wiring import create_secret_store

        controller = getattr(self, "controller", None)
        settings = getattr(controller, "settings", None)
        if settings is None:
            return
        try:
            secrets = create_secret_store(settings.secrets, config_path=controller.config_path)
        except Exception:
            return
        provider_to_secret = {
            "deepl": "deepl_api_key",
            "google": "google_api_key",
            "openrouter": "openrouter_api_key",
            "deepseek": "deepseek_api_key",
            "openai": "openai_api_key",
            "deepgram": "deepgram_api_key",
            "elevenlabs": "elevenlabs_api_key",
            "custom_stt": "custom_stt_api_key",
            "soniox": "soniox_api_key",
            "alibaba_beijing": "alibaba_api_key_beijing",
            "alibaba_singapore": "alibaba_api_key_singapore",
        }
        healed: list[str] = []
        for provider, secret_key in provider_to_secret.items():
            try:
                if getattr(settings.api_key_verified, provider, True):
                    continue
                key = secrets.get(secret_key) or ""
                if not key:
                    continue
                success, _msg = await controller.verify_api_key(provider, key)
                if success:
                    setattr(settings.api_key_verified, provider, True)
                    healed.append(provider)
            except Exception:
                continue
        if not healed:
            return
        with contextlib.suppress(Exception):
            save_settings(controller.config_path, settings)
        controller.log_basic(
            f"[Settings] Startup key re-check: verified OK again: {', '.join(healed)}"
        )
        dash = getattr(self, "view_dashboard", None)
        if dash is not None:
            with contextlib.suppress(Exception):
                dash.set_translator_key_flags(self._translator_key_flags_from_settings(settings))
            with contextlib.suppress(Exception):
                set_flags = getattr(dash, "set_stt_key_flags", None)
                if callable(set_flags):
                    set_flags(self._stt_key_flags_from_settings(settings))

    async def _on_verify_api_key(self, provider: str, key: str) -> tuple[bool, str]:
        success, msg = await self.controller.verify_api_key(provider, key)

        if not self._api_key_verification_matches_current_field(provider, key):
            return success, msg

        # Save verification result to settings
        setattr(self.controller.settings.api_key_verified, provider, success)
        save_settings(self.controller.config_path, self.controller.settings)

        # Sync verification result with dashboard needs_key flags (UI update on user click)
        if provider in ("deepgram", "soniox", "qwen_asr", "elevenlabs", "custom_stt"):
            self.view_dashboard.set_stt_needs_key(not success, update_ui=False)
            try:
                set_flags = getattr(self.view_dashboard, "set_stt_key_flags", None)
                if callable(set_flags):
                    set_flags(self._stt_key_flags_from_settings(self.controller.settings))
            except Exception:
                pass
        elif provider in (
            "google",
            "openrouter",
            "deepseek",
            "openai",
            "alibaba_beijing",
            "alibaba_singapore",
            "deepl",
        ):
            self.view_dashboard.set_translation_needs_key(not success, update_ui=False)
            try:
                set_trans_flags = getattr(self.view_dashboard, "set_translator_key_flags", None)
                if callable(set_trans_flags):
                    set_trans_flags(self._translator_key_flags_from_settings(self.controller.settings))
            except Exception:
                pass
            if provider == "google":
                # the Google key also unlocks Gemini 3.5 Transcribe (speech)
                with contextlib.suppress(Exception):
                    set_flags = getattr(self.view_dashboard, "set_stt_key_flags", None)
                    if callable(set_flags):
                        set_flags(self._stt_key_flags_from_settings(self.controller.settings))
            if success:
                # A verified key must take effect IMMEDIATELY. Without this
                # rebuild, the free-web fallback provider built at startup
                # stayed active — a user entered a valid DeepSeek key and the
                # log kept showing google/bing until the next app restart.
                async def _rebuild_llm_after_key() -> None:
                    with contextlib.suppress(Exception):
                        await self.controller.apply_providers(force_rebuild_llm=True)

                self._queue_settings_mutation_task(_rebuild_llm_after_key)

        return success, msg

    def _on_secret_cleared(self, key: str) -> None:
        """Reset verification status when API key is cleared."""
        # Map secret key name to provider name
        key_to_provider = {
            "deepgram_api_key": "deepgram",
            "elevenlabs_api_key": "elevenlabs",
            "soniox_api_key": "soniox",
            "google_api_key": "google",
            "openrouter_api_key": "openrouter",
            "deepseek_api_key": "deepseek",
            "openai_api_key": "openai",
            "alibaba_api_key": "alibaba_beijing",  # Use beijing as default
            "alibaba_api_key_beijing": "alibaba_beijing",
            "alibaba_api_key_singapore": "alibaba_singapore",
            "deepl_api_key": "deepl",
        }
        provider = key_to_provider.get(key)
        if provider:
            setattr(self.controller.settings.api_key_verified, provider, False)
            save_settings(self.controller.config_path, self.controller.settings)

            # Update dashboard needs_key flag
            if provider in ("deepgram", "soniox", "elevenlabs"):
                self.view_dashboard.set_stt_needs_key(True, update_ui=False)
                try:
                    set_flags = getattr(self.view_dashboard, "set_stt_key_flags", None)
                    if callable(set_flags):
                        set_flags(self._stt_key_flags_from_settings(self.controller.settings))
                except Exception:
                    pass
            elif provider in (
                "google",
                "openrouter",
                "deepseek",
                "openai",
                "alibaba_beijing",
                "alibaba_singapore",
                "deepl",
            ):
                self.view_dashboard.set_translation_needs_key(True, update_ui=False)
                try:
                    set_trans_flags = getattr(self.view_dashboard, "set_translator_key_flags", None)
                    if callable(set_trans_flags):
                        set_trans_flags(self._translator_key_flags_from_settings(self.controller.settings))
                except Exception:
                    pass
                if provider == "google":
                    with contextlib.suppress(Exception):
                        set_flags = getattr(self.view_dashboard, "set_stt_key_flags", None)
                        if callable(set_flags):
                            set_flags(self._stt_key_flags_from_settings(self.controller.settings))

    def _warn_if_loopback_restored(self) -> None:
        """r643: warn only when peer audio is actually being LOOPED BACK INTO
        VRCHAT from the last session - i.e. the peer channel is capturing AND
        the Loopback toggle (chatbox_send_peer) is on, so the other person's
        translated voice is being sent into VRChat's chatbox. Peer translation
        alone (shown in-app/overlay only) is NOT flagged. One-tap turn-off
        disables the loopback (stops the send to VRChat). Fires once at startup."""
        try:
            controller = getattr(self, "controller", None)
            settings = getattr(controller, "settings", None)
            ui_settings = getattr(settings, "ui", None)
            if controller is None or ui_settings is None:
                return
            peer_active = False
            with contextlib.suppress(Exception):
                peer_active = bool(controller.effective_peer_translation_enabled)
            loopback_on = bool(getattr(ui_settings, "chatbox_send_peer", False))
            if not (peer_active and loopback_on):
                return
            from puripuly_heart.ui.i18n import t

            def _turn_off(_e=None) -> None:
                # r644 fix: drive the dashboard's OWN Loopback toggle so its
                # pill + menu update too - calling _on_dashboard_chatbox_send_
                # peer_toggle(False) alone changed the setting/hub but left the
                # dashboard showing it ON. _on_chatbox_peer_btn_click flips the
                # flag, refreshes the pill, and notifies the app to persist.
                with contextlib.suppress(Exception):
                    dv = self.view_dashboard
                    if not bool(getattr(dv, "_chatbox_send_peer", False)):
                        # already off (state changed since the warning showed)
                        self._on_dashboard_chatbox_send_peer_toggle(False)
                        return
                    if not dv._ui_hop(dv._on_chatbox_peer_btn_click):
                        dv._on_chatbox_peer_btn_click()

            snackbar = ft.SnackBar(
                ft.Text(
                    t("startup.loopback_on_warning",
                      default="Heads up: peer audio loopback is ON from your last "
                              "session - the other person's voice is being captured, "
                              "translated, and sent into VRChat's chatbox. Turn it "
                              "off if you did not mean to leave it on."),
                    size=15, color=ft.Colors.WHITE,
                ),
                bgcolor="#cf7b1b",   # _TOGGLE_WARNING orange
                duration=12000,
                behavior=ft.SnackBarBehavior.FLOATING,
                margin=ft.margin.only(bottom=90),
                padding=18,
                action=t("startup.loopback_on_turn_off", default="Turn off"),
                action_color=ft.Colors.WHITE,
                on_action=_turn_off,
            )
            with contextlib.suppress(Exception):
                self.page.open(snackbar)
        except Exception:
            pass

    def _show_snackbar(self, message: str, bgcolor, duration: int = 4000) -> None:
        """Show a snackbar above the bottom nav."""
        snackbar = ft.SnackBar(
            ft.Text(message, size=18, color=ft.Colors.WHITE),
            bgcolor=bgcolor,
            duration=duration,
            behavior=ft.SnackBarBehavior.FLOATING,
            margin=ft.margin.only(bottom=90),
            padding=20,
        )
        self._mark_launch_high_priority_feedback_shown("snackbar", snackbar)
        self.page.open(snackbar)

    def on_overlay_state_changed(
        self,
        *,
        state: str,
        failure_reason: str | None = None,
    ) -> None:
        previous_state = getattr(self, "overlay_state", "unknown")
        self._log_basic(f"[Overlay] State changed: {previous_state} -> {state}")
        self.overlay_state = state
        self.overlay_failure_reason = failure_reason
        self._log_detailed(
            f"[Overlay] State detail: overlay_state={state} failure_reason={failure_reason}"
        )
        self._sync_settings_overlay_runtime_state()
        self.refresh_overlay_peer_contract()


async def main_gui(page: ft.Page, *, config_path, debug_ui_preview: bool = False):
    # Apply the saved UI locale BEFORE building the views, so every t() call at
    # construction renders in the right language. The controller only set the locale
    # later (during start()), which left many construction-time labels, tooltips, and
    # buttons in English because apply_locale() only re-translates some of them.
    with contextlib.suppress(Exception):
        from puripuly_heart.config.settings import load_settings
        from puripuly_heart.ui.i18n import set_locale as _set_locale_early

        _early_locale = load_settings(config_path).ui.locale
        if _early_locale:
            _set_locale_early(_early_locale)

    # per-day spend for the usage ring's "this week", kept next to the
    # settings file (attached here, not in TranslatorApp, so tests that build
    # the app never write a ledger)
    with contextlib.suppress(Exception):
        from puripuly_heart.providers.llm.openai_chat import USAGE as _OPENAI_USAGE

        _OPENAI_USAGE.attach_ledger(Path(config_path).parent / "openai_usage.json")

    app = TranslatorApp(
        page,
        config_path=config_path,
        debug_ui_preview=debug_ui_preview,
    )

    # r626: the desktop client disconnecting IS the window closing — there is
    # no orderly stop() on this path, flet just cancels everything. Mark
    # shutdown so in-flight/queued local decodes stand down instead of holding
    # teardown (providers/stt/local_qwen_sherpa.py checks the flag), and arm a
    # watchdog so a wedged native call can never leave a zombie process the
    # user has to force-kill (observed 2026-08-28: peer utterance mid-decode
    # at close froze the process until task-manager kill).
    #
    # MUST be async: flet 0.28.3 awaits coroutine handlers inline, but hands
    # a SYNC handler to page.run_thread — a loop callback onto the pool
    # executor that FletSocketServer.close() has already shut down by the
    # time disconnect dispatches, so a sync handler here silently never runs.
    async def _on_page_disconnect(_event: object) -> None:
        from puripuly_heart.core.shutdown import arm_exit_watchdog, begin_shutdown

        begin_shutdown("flet page disconnected (window closed)")
        arm_exit_watchdog(15.0)

    page.on_disconnect = _on_page_disconnect

    # r639: reveal the window as soon as it EXISTS and the dashboard is built
    # (~2 s), not after the whole speech pipeline finishes inside start()
    # (~10 s - the window sat hidden for 8 s while peer STT warmed to green).
    # r636 tried this and failed: it called boot_stealth.finish() before the
    # flet window had been parked, so finish() restored nothing yet latched
    # its done-flag and disarmed the watchdog -> invisible window all session.
    # The fix is to gate the early finish() on boot_stealth confirming it has
    # actually parked a real window (parked_count() >= 1). finish() itself is
    # unchanged from the proven r631 path; it just runs earlier, under the same
    # precondition (a parked window present) that made it reliable at 10 s.
    # The post-start finish() below stays as an idempotent fallback, and the
    # 8 s backstop in _setup_page covers a start() that dies outright.
    async def _early_reveal() -> None:
        from puripuly_heart import boot_stealth as _bs

        # Wait for a parked window AND loaded settings (start()'s first act),
        # so the reveal uses the saved size. Cap ~7 s; if it never parks, the
        # post-start reveal and the backstop still handle it.
        parked = False
        for _ in range(46):
            _s = getattr(app.controller, "settings", None)
            if _bs.parked_count() >= 1 and _s is not None:
                parked = True
                break
            await asyncio.sleep(0.15)
        if not parked:
            logger.info("[Reveal] early reveal skipped: no parked window after ~7 s")
            return
        with contextlib.suppress(Exception):
            _ui = getattr(getattr(app.controller, "settings", None), "ui", None)
            if _ui is not None:
                _w = getattr(_ui, "window_width", 0) or 0
                _h = getattr(_ui, "window_height", 0) or 0
                if _w >= MIN_WINDOW_WIDTH:
                    app.page.window.width = _w
                if _h >= MIN_WINDOW_HEIGHT:
                    app.page.window.height = _h
        with contextlib.suppress(Exception):
            app.page.window.opacity = 0.0        # r641: start transparent
            app.page.window.visible = True
            app.page.update()
            _bs.finish()                         # move on-screen (still at 0)
        _close_boot_splash()
        await _fade_window_in(app.page)          # r641: soft fade-in
        logger.info("[Reveal] early reveal: window shown (parked=%d)",
                    _bs.parked_count())

    with contextlib.suppress(Exception):
        app.page.run_task(_early_reveal)

    await app.controller.start()

    # Sync dashboard button states from loaded settings (mute sync, loopback, STT label)
    try:
        app._sync_dashboard_from_controller_settings()
    except Exception:
        pass

    # Populate the DeepL usage strip if DeepL is the active translator on startup
    try:
        app.page.run_task(app._refresh_deepl_usage_display)
    except Exception:
        pass

    # Avatar menu controls: tell an avatar that is already loaded what is on,
    # then keep it in step with app-side changes
    with contextlib.suppress(Exception):
        app.on_avatar_change()

    # Wire VRChat OSC mute state callback → dashboard orange "syncing" indicator
    try:
        _vms = getattr(app.controller, "vrc_mic_state", None)
        if _vms is not None:
            _vms.on_state_changed = app._on_vrc_mute_osc_state_changed
    except Exception:
        pass

    # Restore saved window size (settings loaded by controller.start)
    try:
        _ui = getattr(getattr(app.controller, "settings", None), "ui", None)
        if _ui is not None:
            _w = getattr(_ui, "window_width", 0) or 0
            _h = getattr(_ui, "window_height", 0) or 0
            if _w >= MIN_WINDOW_WIDTH:
                app.page.window.width = _w
            if _h >= MIN_WINDOW_HEIGHT:
                app.page.window.height = _h
            if _w >= MIN_WINDOW_WIDTH or _h >= MIN_WINDOW_HEIGHT:
                app.page.update()
    except Exception:
        pass

    # The boot window is parked off-screen by boot_stealth's watchdog (the
    # flet client ignores FLET_APP_HIDDEN); disarm it and show the window now
    # that size/icon/layout are final.
    try:
        from puripuly_heart import boot_stealth as _bs
        app.page.window.opacity = 1.0   # r641: clear any early-fade transparency
        app.page.window.visible = True
        app.page.update()
        _bs.finish()
    except Exception:
        pass
    _close_boot_splash()  # r639: also close the splash if the early path didn't

    # r642: warn if peer-audio loopback auto-restored ON from last session.
    with contextlib.suppress(Exception):
        app._warn_if_loopback_restored()

    # Setup checkbox hand-off: the installer leaves a one-shot marker asking
    # the app to fetch optional modules on first launch — the in-app module
    # installer already handles progress UI and China-friendly mirrors.
    try:
        import os as _os

        _marker = (Path(_os.environ.get("LOCALAPPDATA", ""))
                   / "puripuly-heart" / "pending_module_installs.json")
        if _marker.is_file():
            import json as _json
            _req = {}
            with contextlib.suppress(Exception):
                _req = _json.loads(_marker.read_text(encoding="utf-8"))
            with contextlib.suppress(Exception):
                _marker.unlink()
            from puripuly_heart.core import steam_module as _steam_mod
            if _req.get("steam") and not _steam_mod.module_ready():
                app._steam_module_install_prompt()
    except Exception:
        pass

    # OCR PROTOTYPE BRANCH: update checks are DISABLED. This test build runs
    # alongside the release install; an auto-download would swap release files
    # over this build and silently remove the OCR feature under test.
    _OCR_PROTO_NO_UPDATES = True
    if not _OCR_PROTO_NO_UPDATES:
        # Check for updates in background
        update_kwargs = {"log_detailed": app._log_detailed}
        try:
            update_parameters = inspect.signature(_check_and_notify_update).parameters
        except (TypeError, ValueError):
            update_parameters = {}
        if "on_launch_snackbar_shown" in update_parameters or any(
            parameter.kind == inspect.Parameter.VAR_KEYWORD
            for parameter in update_parameters.values()
        ):
            update_kwargs["on_launch_snackbar_shown"] = (
                lambda snackbar: app._mark_launch_high_priority_feedback_shown("update", snackbar)
            )
        await _check_and_notify_update(page, **update_kwargs)


    # r322: announce a completed self-update ONCE — users updated at
    # launch otherwise never learn what changed ("i expected it to inform
    # me of the changes but i never see anything").
    try:
        from puripuly_heart.config.settings import save_settings
        from puripuly_heart.core.updater import current_build_number

        settings_obj = getattr(app.controller, "settings", None)
        config_path = getattr(app.controller, "config_path", None)
        if settings_obj is not None:
            running_build = current_build_number()
            previous_build = int(getattr(settings_obj.ui, "last_run_build", 0) or 0)
            # r325: a missing stamp on an EXISTING config means "updated
            # from a pre-stamp build", not "fresh install" — the r324
            # rollout proved it: the user updated in and saw nothing
            # because the stamp only began existing that launch. Only a
            # genuinely fresh install skips the announcement.
            fresh_install = bool(
                getattr(app.controller, "settings_created_fresh", False)
            )
            if running_build > 0 and previous_build != running_build:
                # r328: stamp FIRST — a dialog failure must cost one missed
                # announcement, not an every-launch retry loop (the r327
                # dialog raised before the stamp line, so the failure
                # repeated on every start with only a log line to show).
                settings_obj.ui.last_run_build = running_build
                if config_path is not None:
                    save_settings(config_path, settings_obj)
                show_notes = bool(
                    getattr(settings_obj.ui, "show_update_notes_on_launch", True)
                )
                if show_notes and (previous_build > 0 or not fresh_install):
                    # r329: compact purpose-built dialog. The warm document
                    # dialog (600px, large body, X + text button) filled the
                    # window for a few changelog lines — "way too huge".
                    from puripuly_heart.core.changelog import (
                        current_build_notes_localized,
                    )
                    from puripuly_heart.ui.components.update_notes_dialog import (
                        open_update_notes_dialog,
                    )

                    bullets = list(current_build_notes_localized(get_locale()))
                    if not bullets:
                        bullets = [t("app.updated_notice_fallback")]
                    def _set_hide_future(hidden: bool) -> None:
                        # r331: ticking the box in the dialog persists the
                        # opt-out immediately — same flag as the Settings card.
                        settings_obj.ui.show_update_notes_on_launch = not hidden
                        with contextlib.suppress(Exception):
                            if config_path is not None:
                                save_settings(config_path, settings_obj)

                    from puripuly_heart.core.changelog import (
                        current_build_heading_date,
                    )

                    open_update_notes_dialog(
                        page,
                        header=t("app.updated_dialog.title").format(
                            tag=f"r{running_build}"
                        ),
                        bullets=bullets,
                        close_label=t("common.close"),
                        release_date=current_build_heading_date(get_locale()),
                        hide_future_label=t("app.updated_dialog.hide_future"),
                        on_hide_future_changed=_set_hide_future,
                    )
    except Exception:
        logger.exception("post-update notice failed")

    # Silent build-number check → sidebar update button (shared flow with
    # the About card; no-op in source runs, quiet on network failure).
    # Re-checks every 2h: the launch-only check meant an update shipped
    # mid-session never surfaced the button — the user had to find
    # "Check for updates" in settings by hand.
    try:
        from puripuly_heart.ui.update_flow import get_update_flow

        async def _periodic_update_check() -> None:
            import asyncio as _aio

            # r322: the launch check used to be ONE attempt, then silence
            # for 2 hours. A transient failure (or a release whose assets
            # were mid-replacement at that exact second) meant the app sat
            # outdated all session with no visible reason — observed live:
            # a launch made no version.json request at all while a manual
            # "Check for updates" minutes later found r321. Retry on a
            # short ladder until one check SUCCEEDS, then settle into 2h.
            flow = get_update_flow()
            for delay_s in (0, 45, 120, 300, 600):
                if delay_s:
                    await _aio.sleep(delay_s)
                with contextlib.suppress(Exception):
                    await flow.check_silently()
                if flow.state in ("available", "downloading", "ready", "restarting"):
                    break
                if flow.remote is not None and not flow.last_error:
                    break  # check succeeded: genuinely up to date
                logger.info(
                    "[UpdateFlow] launch check inconclusive (state=%s "
                    "error=%r) — retrying",
                    flow.state,
                    flow.last_error,
                )
            while True:
                await _aio.sleep(2 * 60 * 60)
                with contextlib.suppress(Exception):
                    await flow.check_silently()

        page.run_task(_periodic_update_check)
    except Exception:
        pass

    # Re-verify saved API keys whose persisted flag went stale-false, so the
    # dashboard pickers don't grey out working providers until the user visits
    # the settings API page.
    try:
        page.run_task(app._startup_heal_key_verification)
    except Exception:
        pass

    # OCR chat feed: the overlay appends each completed OCR translation to a
    # jsonl file; tail it and log 'Received OCR' chat entries (toggleable via
    # the OCR pill's right-click menu).
    async def _ocr_feed_poller() -> None:
        import asyncio as _aio
        import json as _json
        import os as _os

        feed = _os.path.join(_os.path.expanduser("~"), "AppData", "Local",
                             "puripuly-heart", "ocr_feed.jsonl")
        try:  # start at the end — don't replay previous sessions
            pos = _os.path.getsize(feed)
        except Exception:
            pos = 0
        while True:
            await _aio.sleep(1.0)
            try:
                size = _os.path.getsize(feed)
            except Exception:
                continue
            if size < pos:
                pos = 0  # a new overlay session truncated/recreated the file
            if size == pos:
                continue
            # BINARY read + only consume COMPLETE (newline-terminated) lines.
            # The overlay appends concurrently; a text-mode read could grab a
            # half-written line (json fails -> dropped) and tell() byte/char
            # offsets mismatch on CJK, so an entry occasionally never reached
            # chat despite being in the feed. Byte-exact positions fix both.
            try:
                with open(feed, "rb") as fh:
                    fh.seek(pos)
                    raw = fh.read()
            except Exception:
                continue
            nl = raw.rfind(b"\n")
            if nl < 0:
                continue  # only a partial line so far — wait for the newline
            complete = raw[:nl + 1]
            pos += len(complete)  # advance past whole lines only
            chunk = complete.decode("utf-8", errors="ignore")
            for line in chunk.splitlines():
                line = line.strip()
                if not line:
                    continue
                try:
                    d = _json.loads(line)
                except Exception:
                    continue
                from puripuly_heart.ui.i18n import t as _t
                _is_paste = bool(d.get("paste"))
                if _is_paste:
                    _st = str(d.get("status") or "")
                    _rid = str(d.get("id") or "")
                    if _rid:
                        with contextlib.suppress(Exception):
                            if app.view_dashboard.resolve_paste_entry(
                                    _rid, str(d.get("src", "")),
                                    str(d.get("dst", "")), _st,
                                    rendered=str(d.get("img", "") or ""),
                                    colors=d.get("colors") or None,
                                    colseg=d.get("colseg") or None):
                                continue
                    if _st:
                        with contextlib.suppress(Exception):
                            app.view_dashboard._notice_ocr_paste(
                                _t("dashboard.ocr.paste.empty",
                                   default="No readable text in that image")
                                if _st == "empty" else
                                _t("dashboard.ocr.paste.failed",
                                   default="Could not read that image"))
                        continue
                elif not getattr(app.view_dashboard, "ocr_log_chat", True):
                    continue
                # PER-LINE isolation: a throw here (e.g. a transient flet
                # control-update race) must NOT abort the whole batch —
                # a chunk-level try/except silently dropped every entry
                # after the first failing one ("why wasn't this logged?").
                try:
                    app.view_dashboard.append_chat_entry(
                        channel="ocr", source="ocr",
                        source_text=str(d.get("src", "")),
                        translated_text=str(d.get("dst", "")))
                except Exception:
                    logger.exception(
                        "[OCR] feed->chat entry failed: %.60s",
                        d.get("src", ""))

    try:
        page.run_task(_ocr_feed_poller)
    except Exception:
        pass

    # OCR translation BRIDGE: the overlay can't call paid/LLM providers
    # itself (no keys there). It writes request lines; we translate with
    # the app's own provider stack — same keys, quota accounting and
    # managed plumbing as the chat translator — and write results back.
    # Free web engines (bing/google/papago) never come through here.
    async def _ocr_xlat_bridge() -> None:
        import asyncio as _aio
        import copy as _copy
        import json as _json
        import os as _os
        import uuid as _uuid

        base = _os.path.join(_os.path.expanduser("~"), "AppData", "Local",
                             "puripuly-heart")
        req_p = _os.path.join(base, "ocr_xlat_req.jsonl")
        res_p = _os.path.join(base, "ocr_xlat_res.jsonl")
        pos = 0
        providers: dict[str, object] = {}

        def _provider_for(model_value: str):
            prov = providers.get(model_value)
            if prov is not None:
                return prov
            from puripuly_heart.app.wiring import (create_llm_provider,
                                                   create_secret_store)
            from puripuly_heart.config.settings import (
                TranslationModel, materialize_translation_settings)
            matched = next((m for m in TranslationModel
                            if m.value == model_value), None)
            if matched is None:
                raise ValueError(f"unknown OCR model {model_value!r}")
            settings = _copy.deepcopy(app.controller.settings)
            settings.translation.model = matched
            settings = materialize_translation_settings(settings)
            secrets = create_secret_store(
                settings.secrets, config_path=app.controller.config_path)
            prov = create_llm_provider(
                settings, secrets=secrets,
                managed_release_service=getattr(
                    app.controller,
                    "_managed_openrouter_release_service", None),
                managed_delegate_ready=getattr(
                    app.controller, "_on_managed_trial_delegate_ready",
                    None),
                runtime_logging=None,
            )
            providers[model_value] = prov
            return prov

        while True:
            await _aio.sleep(0.25)
            try:
                sz = _os.path.getsize(req_p)
            except OSError:
                continue
            if sz < pos:
                pos = 0  # overlay truncated the file on boot
            if sz == pos:
                continue
            try:
                with open(req_p, encoding="utf-8", errors="ignore") as fh:
                    fh.seek(pos)
                    chunk = fh.read()
                    pos = fh.tell()
            except Exception:
                continue
            for line in chunk.splitlines():
                line = line.strip()
                if not line:
                    continue
                rid = None
                out = None
                try:
                    d = _json.loads(line)
                    rid = d.get("id")
                    prov = _provider_for(str(d.get("model", "")))
                    tr = await prov.translate(
                        utterance_id=_uuid.uuid4(),
                        text=str(d.get("text", "")),
                        system_prompt=(
                            "You are a translator. Translate the user's "
                            "text into the target language. Output ONLY "
                            "the translation — no explanations."),
                        source_language=str(d.get("src", "") or "auto"),
                        target_language=str(d.get("tgt", "") or "en"),
                    )
                    xlat = (getattr(tr, "translated_text", None)
                            or getattr(tr, "text", "") or "")
                    out = {"id": rid, "xlat": str(xlat)}
                except Exception as exc:
                    logger.warning("[OCR] xlat bridge error: %s", exc)
                    if rid is not None:
                        out = {"id": rid, "error": str(exc)[:200]}
                if out is not None:
                    try:
                        with open(res_p, "a", encoding="utf-8") as fh:
                            fh.write(_json.dumps(out, ensure_ascii=False)
                                     + "\n")
                    except Exception:
                        pass

    try:
        page.run_task(_ocr_xlat_bridge)
    except Exception:
        pass

    # Warn at launch when a SAVED channel language isn't supported by that
    # channel's STT provider (e.g. an Indonesian preset restored onto the local
    # Qwen model). Interactive changes already warn; a bad saved combo didn't.
    try:
        from puripuly_heart.core.language import get_stt_compatibility_warning
        from puripuly_heart.ui.i18n import language_name as _lang_name

        _s = app.controller.settings
        startup_warning = None
        _src = getattr(_s.languages, "source_language", "") or ""
        if _src:
            startup_warning = get_stt_compatibility_warning(_src, _s.provider.stt.value)
        _peer_src = getattr(_s.languages, "peer_source_language", "") or ""
        if startup_warning is None and _peer_src:
            startup_warning = get_stt_compatibility_warning(
                _peer_src, _s.provider.peer_stt.value
            )
        if startup_warning is not None:
            app._show_snackbar(
                t(startup_warning.key, language=_lang_name(startup_warning.language_code)),
                ft.Colors.ORANGE_700,
                duration=8000,
            )
    except Exception:
        pass

    # GitHub star prompt disabled


async def _check_and_notify_update(
    page: ft.Page,
    log_detailed=None,
    on_launch_snackbar_shown=None,
) -> None:
    """Check for updates and show notification as a toast."""
    try:
        update_info = await check_for_update()
        if update_info is None:
            return

        def _open_download(_e):
            webbrowser.open(update_info.download_url)
            snackbar.open = False
            page.update()

        snackbar = ft.SnackBar(
            content=ft.Row(
                controls=[
                    ft.Icon(
                        name=ft.Icons.SYSTEM_UPDATE,
                        color=ft.Colors.WHITE,
                        size=28,
                    ),
                    ft.Text(
                        t("update.available", version=update_info.version),
                        color=ft.Colors.WHITE,
                        size=18,
                        font_family=font_for_language(get_locale()),
                        expand=True,
                    ),
                    ft.TextButton(
                        text=t("update.download"),
                        on_click=_open_download,
                        style=ft.ButtonStyle(
                            color=ft.Colors.WHITE,
                            text_style=ft.TextStyle(
                                size=18,
                                font_family=font_for_language(get_locale()),
                            ),
                            overlay_color=COLOR_PRIMARY,
                        ),
                    ),
                ],
                alignment=ft.MainAxisAlignment.START,
                vertical_alignment=ft.CrossAxisAlignment.CENTER,
                spacing=12,
            ),
            bgcolor=COLOR_SUCCESS,
            behavior=ft.SnackBarBehavior.FLOATING,
            margin=ft.margin.only(bottom=90),
            padding=20,
            duration=30000,  # 30초
            show_close_icon=True,
            close_icon_color=ft.Colors.WHITE,
        )
        page.open(snackbar)
        if callable(on_launch_snackbar_shown):
            on_launch_snackbar_shown(snackbar)

    except Exception as exc:
        message = f"[Update] Check notification failed: {exc}"
        if callable(log_detailed):
            log_detailed(message)
            return
        logger.debug(message)
