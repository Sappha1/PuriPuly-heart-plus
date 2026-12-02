"""Second launch: bring the running app window forward instead of exiting
silently. Falls back to a small notice when the window cannot be found or
Windows refuses the focus change."""

from __future__ import annotations

import ctypes
import sys
from ctypes import wintypes

_SW_RESTORE = 9
_MB_ICONINFORMATION = 0x40
_MB_SETFOREGROUND = 0x10000


def _user32() -> ctypes.WinDLL:
    user32 = ctypes.WinDLL("user32", use_last_error=True)
    user32.FindWindowW.argtypes = [wintypes.LPCWSTR, wintypes.LPCWSTR]
    user32.FindWindowW.restype = wintypes.HWND
    user32.IsWindowVisible.argtypes = [wintypes.HWND]
    user32.IsWindowVisible.restype = wintypes.BOOL
    user32.IsIconic.argtypes = [wintypes.HWND]
    user32.IsIconic.restype = wintypes.BOOL
    user32.ShowWindow.argtypes = [wintypes.HWND, ctypes.c_int]
    user32.ShowWindow.restype = wintypes.BOOL
    user32.SetForegroundWindow.argtypes = [wintypes.HWND]
    user32.SetForegroundWindow.restype = wintypes.BOOL
    user32.MessageBoxW.argtypes = [wintypes.HWND, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.UINT]
    user32.MessageBoxW.restype = ctypes.c_int
    return user32


def _texts() -> tuple[str, str]:
    """(window title, already-running notice) in the user's UI language."""
    from puripuly_heart.ui.i18n import t_for_locale

    locale = "en"
    try:
        from puripuly_heart.config.paths import default_settings_path
        from puripuly_heart.config.settings import load_settings

        locale = load_settings(default_settings_path()).ui.locale or "en"
    except Exception:
        try:
            from puripuly_heart.config.settings import (
                detect_system_locale,
                resolve_first_run_ui_locale,
            )

            locale = resolve_first_run_ui_locale(detect_system_locale())
        except Exception:
            pass
    return (t_for_locale(locale, "app.title"),
            t_for_locale(locale, "app.already_running"))


def notify_running_instance(user32: ctypes.WinDLL | None = None) -> str:
    """'focused' when the running window came forward, 'notified' when the
    notice was shown instead, 'skipped' off Windows."""
    if sys.platform != "win32" and user32 is None:
        return "skipped"
    user32 = _user32() if user32 is None else user32
    title, notice = _texts()
    window = user32.FindWindowW(None, title)
    if window and user32.IsWindowVisible(window):
        if user32.IsIconic(window):
            user32.ShowWindow(window, _SW_RESTORE)
        if user32.SetForegroundWindow(window):
            return "focused"
    user32.MessageBoxW(None, notice, title, _MB_ICONINFORMATION | _MB_SETFOREGROUND)
    return "notified"
