"""Ask one exact window to close, once, and say only whether Windows accepted the command.

An order names one window, so nothing is searched here. The window is read again, because time
passed since the person saw it. Reading sends no message, so a program that stopped answering
cannot stop this process. No other message is sent, no process is ended, and nothing is tried
again. What became of the window is for Phoenix to see.
"""

from __future__ import annotations

import ctypes
import hashlib
from collections.abc import Callable
from ctypes import wintypes

from theos.governed.launch import (
    _ADVAPI32,
    _KERNEL32,
    _creation_time,
    _declare,
    _image,
    _same_path,
)
from theos.governed.protocol import Refusal, WindowTarget

_WM_SYSCOMMAND = 0x0112
_SC_CLOSE = 0xF060  # The same as a click on the X.
_TEXT_UNITS = 1_024
_PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
_TOKEN_QUERY = 0x0008
_TOKEN_INTEGRITY_LEVEL = 25
_OWNER = 4
_EXTENDED_STYLE = -20
_TOOL_WINDOW = 0x0080
_CLOAKED = 14
# Consoles, and the windows that together are the Windows desktop.
_SYSTEM_CLASSES = frozenset(
    {
        "ConsoleWindowClass",
        "PseudoConsoleWindow",
        "Progman",
        "WorkerW",
        "Shell_TrayWnd",
        "Shell_SecondaryTrayWnd",
    }
)

_USER32 = ctypes.WinDLL("user32", use_last_error=True)
_DWMAPI = ctypes.WinDLL("dwmapi")
_BOOL, _DWORD, _HANDLE, _HWND = wintypes.BOOL, wintypes.DWORD, wintypes.HANDLE, wintypes.HWND
_INT, _POINTER = ctypes.c_int, ctypes.c_void_p
for _name in ("IsWindowVisible", "IsWindowEnabled", "IsHungAppWindow"):
    _declare(_USER32, _name, _BOOL, _HWND)
for _name in ("GetClassNameW", "InternalGetWindowText"):
    _declare(_USER32, _name, _INT, _HWND, wintypes.LPWSTR, _INT)
_declare(_USER32, "GetWindow", _HWND, _HWND, wintypes.UINT)
_declare(_USER32, "GetWindowLongW", wintypes.LONG, _HWND, _INT)
_declare(_USER32, "GetWindowThreadProcessId", _DWORD, _HWND, ctypes.POINTER(_DWORD))
_declare(_USER32, "PostMessageW", _BOOL, _HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)
_declare(_DWMAPI, "DwmGetWindowAttribute", ctypes.c_long, _HWND, _DWORD, _POINTER, _DWORD)
_declare(_KERNEL32, "OpenProcess", _HANDLE, _DWORD, _BOOL, _DWORD)
_declare(_ADVAPI32, "GetSidSubAuthorityCount", ctypes.POINTER(ctypes.c_ubyte), _POINTER)
_declare(_ADVAPI32, "GetSidSubAuthority", ctypes.POINTER(_DWORD), _POINTER, _DWORD)


def close_window(
    executable: str, target: WindowTarget, *, still_ordered: Callable[[], bool]
) -> Refusal | None:
    """Send the close command once, or return why nothing was sent."""

    refusal = _refusal(executable, target)
    if refusal is not None:
        return refusal
    if not still_ordered():
        return Refusal.ORDER_REFUSED
    if not _USER32.PostMessageW(target.number, _WM_SYSCOMMAND, _SC_CLOSE, 0):
        return Refusal.WINDOWS_REFUSED
    return None


def _refusal(executable: str, target: WindowTarget) -> Refusal | None:
    """Compare what is on the screen now with the window that the person approved."""

    window = target.number
    thread, number = _thread_and_process(window)
    creation_time, program, permission = _process(number)
    if (thread, number, creation_time) != (target.thread, target.process, target.creation_time):
        return Refusal.WINDOW_CHANGED
    # Windows does not stop a close command to a program with more permission, so this has to.
    own = _permission(_KERNEL32.GetCurrentProcess())
    if own is None or permission is None or permission > own:
        return Refusal.WINDOW_PROTECTED
    if not _same_path(program, executable):
        return Refusal.WINDOW_PROTECTED
    # Only here is it known that the text belongs to the program of the order.
    kind = _text(_USER32.GetClassNameW, window)
    title = _text(_USER32.InternalGetWindowText, window)
    if (_sha256(kind), _sha256(title)) != (target.class_sha256, target.title_sha256):
        return Refusal.WINDOW_CHANGED
    if not _stands_alone(window):
        return Refusal.WINDOW_CHANGED
    if kind in _SYSTEM_CLASSES:
        return Refusal.WINDOW_PROTECTED
    if _USER32.IsHungAppWindow(window):
        return Refusal.WINDOW_NOT_RESPONDING
    if not _USER32.IsWindowEnabled(window):
        return Refusal.QUESTION_OPEN
    return None


def _thread_and_process(window: int) -> tuple[int, int]:
    number = wintypes.DWORD()
    thread = _USER32.GetWindowThreadProcessId(window, ctypes.byref(number))
    return thread, number.value


def _process(number: int) -> tuple[int | None, str, int | None]:
    """Return when it started, its file, and its permission, as far as Windows says."""

    process = _KERNEL32.OpenProcess(_PROCESS_QUERY_LIMITED_INFORMATION, False, number)
    if not process:
        return None, "", None
    try:
        return _creation_time(process), _image(process), _permission(process)
    finally:
        _KERNEL32.CloseHandle(process)


def _permission(process: int) -> int | None:
    """Return the integrity level of a process, or None when Windows does not say."""

    token = wintypes.HANDLE()
    if not _ADVAPI32.OpenProcessToken(process, _TOKEN_QUERY, ctypes.byref(token)):
        return None
    try:
        label, returned = ctypes.create_string_buffer(256), wintypes.DWORD()
        if not _ADVAPI32.GetTokenInformation(
            token, _TOKEN_INTEGRITY_LEVEL, label, len(label), ctypes.byref(returned)
        ):
            return None
        identity = ctypes.cast(label, ctypes.POINTER(ctypes.c_void_p))[0]
        last = _ADVAPI32.GetSidSubAuthorityCount(identity)[0] - 1
        return _ADVAPI32.GetSidSubAuthority(identity, last)[0]
    finally:
        _KERNEL32.CloseHandle(token)


def _text(function: Callable[..., int], window: int) -> str:
    """Return a class or a title. Neither of the two functions waits for the program."""

    buffer = ctypes.create_unicode_buffer(_TEXT_UNITS)
    function(window, buffer, len(buffer))
    return buffer.value


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-16-le", "surrogatepass")).hexdigest()


def _stands_alone(window: int) -> bool:
    """Leave out what a person does not see as a window: hidden ones, tool tips, and dialogs."""

    # A window of another virtual desktop is visible for Windows, but it is cloaked.
    cloaked = wintypes.DWORD()
    _DWMAPI.DwmGetWindowAttribute(window, _CLOAKED, ctypes.byref(cloaked), ctypes.sizeof(cloaked))
    owner = _USER32.GetWindow(window, _OWNER)
    return bool(
        _USER32.IsWindowVisible(window)
        and not cloaked.value
        and not _USER32.GetWindowLongW(window, _EXTENDED_STYLE) & _TOOL_WINDOW
        and not (owner and _USER32.IsWindowVisible(owner))
    )
