"""A Windows program for the tests. It makes windows on the named desktop, and changes them.

Each line of the input is one command as JSON, and each command is answered with one line. The
program tells its own identity, so a test does not need the code that it tests to know it.
"""

from __future__ import annotations

import ctypes
import json
import os
import queue
import sys
import threading
import time
from ctypes import wintypes

USER32 = ctypes.WinDLL("user32", use_last_error=True)
KERNEL32 = ctypes.WinDLL("kernel32", use_last_error=True)
HANDLE, INTEGER, TEXT = wintypes.HWND, ctypes.c_int, wintypes.LPCWSTR
MESSAGE = (HANDLE, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)
PROCEDURE = ctypes.WINFUNCTYPE(ctypes.c_ssize_t, *MESSAGE)
WM_CLOSE = 0x0010
OF_WINDOWS = {0x000F, 0x031F}  # Painting, and a change of the frame. Nobody asks for them.
SHOW = {"hide": 0, "show": 4, "minimize": 7}


class WindowClass(ctypes.Structure):
    _fields_ = [
        ("style", wintypes.UINT),
        ("procedure", PROCEDURE),
        ("extra", INTEGER * 2),
        ("handles", wintypes.HANDLE * 4),
        ("menu", TEXT),
        ("name", TEXT),
    ]


for function, result, *arguments in (
    (USER32.OpenDesktopW, HANDLE, TEXT, wintypes.DWORD, wintypes.BOOL, wintypes.DWORD),
    (USER32.SetThreadDesktop, wintypes.BOOL, HANDLE),
    (USER32.RegisterClassW, wintypes.ATOM, ctypes.POINTER(WindowClass)),
    (USER32.CreateWindowExW, HANDLE, wintypes.DWORD, TEXT, TEXT, wintypes.DWORD)
    + (*[INTEGER] * 4, *[HANDLE] * 3, ctypes.c_void_p),
    (USER32.SetWindowTextW, wintypes.BOOL, HANDLE, TEXT),
    (USER32.ShowWindow, wintypes.BOOL, HANDLE, INTEGER),
    (USER32.EnableWindow, wintypes.BOOL, HANDLE, wintypes.BOOL),
    (USER32.IsWindow, wintypes.BOOL, HANDLE),
    (USER32.DestroyWindow, wintypes.BOOL, HANDLE),
    (USER32.DefWindowProcW, ctypes.c_ssize_t, *MESSAGE),
    (KERNEL32.GetCurrentProcess, wintypes.HANDLE),
    (
        KERNEL32.GetProcessTimes,
        wintypes.BOOL,
        wintypes.HANDLE,
        *[ctypes.POINTER(wintypes.FILETIME)] * 4,
    ),
):
    function.restype = result
    function.argtypes = arguments


def created() -> int:
    times = [wintypes.FILETIME() for _ in range(4)]
    KERNEL32.GetProcessTimes(KERNEL32.GetCurrentProcess(), *map(ctypes.byref, times))
    return times[0].dwHighDateTime << 32 | times[0].dwLowDateTime


def main() -> None:
    assert USER32.SetThreadDesktop(USER32.OpenDesktopW(sys.argv[1], 0, False, 0x10000000))
    commands: queue.SimpleQueue[str] = queue.SimpleQueue()

    def listen() -> None:
        for line in sys.stdin:
            commands.put(line)
        os._exit(0)  # The test ended, also when it failed.

    received: list[tuple[int, int]] = []  # What came from another program.
    stubborn: set[int] = set()

    @PROCEDURE
    def answer(window: int, message: int, first: int, second: int) -> int:
        if USER32.InSendMessage() and message not in OF_WINDOWS:
            received.append((message, first))
        if message == WM_CLOSE and window in stubborn:
            return 0
        return USER32.DefWindowProcW(window, message, first, second)

    threading.Thread(target=listen, daemon=True).start()
    known: set[str] = set()
    message = wintypes.MSG()
    while True:
        while USER32.PeekMessageW(ctypes.byref(message), None, 0, 0, 1):
            if message.message not in OF_WINDOWS:
                received.append((message.message, message.wParam))
            USER32.DispatchMessageW(ctypes.byref(message))
        try:
            command = json.loads(commands.get(timeout=0.01))
        except queue.Empty:
            continue
        window, action, value = command.get("window"), command["do"], None
        if action == "create":
            kind = command.get("kind", "TheHandsTestWindow")
            if kind not in known:
                known.add(kind)
                register = WindowClass(procedure=answer, name=kind)
                assert USER32.RegisterClassW(ctypes.byref(register)), kind
            window = USER32.CreateWindowExW(
                *(command.get("extended", 0), kind, command["title"], 0x00CF0000),
                *(10, 10, 300, 200, command.get("owner"), None, None, None),
            )
            assert window
            if command.get("shown", True):
                USER32.ShowWindow(window, SHOW["show"])
        elif action == "title":
            USER32.SetWindowTextW(window, command["title"])
        elif action in SHOW:
            USER32.ShowWindow(window, SHOW[action])
        elif action in {"enable", "disable"}:
            USER32.EnableWindow(window, action == "enable")
        elif action == "destroy":
            USER32.DestroyWindow(window)
        elif action == "stay":
            stubborn.add(window)
        elif action == "exists":
            value = bool(USER32.IsWindow(window))
        elif action == "received":
            value = received[:]
            received.clear()
        identity = {"thread": KERNEL32.GetCurrentThreadId(), "process": os.getpid()}
        reply = {"window": window, "value": value, "creation_time": created(), **identity}
        print(json.dumps(reply), flush=True)
        if action == "stop answering":
            time.sleep(600)


main()
