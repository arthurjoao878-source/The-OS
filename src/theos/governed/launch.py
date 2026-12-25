"""Create one process from one exact file, and say only what is known about it.

There is no search by name, no shell, no argument, and no check by process name. The new process
receives no handle and none of the variables of this one, and it lives outside the session of the
executor, so that it stays open after the task.
"""

from __future__ import annotations

import ctypes
import hashlib
import msvcrt
import os
import stat
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from ctypes import wintypes

from theos.governed.protocol import CreatedProcess, Refusal

MAX_PROGRAM_BYTES = 1024 * 1024 * 1024

_READ_CHUNK_BYTES = 1024 * 1024
_END_WAIT_MS = 2_000
_REMOVED_VARIABLES = ("PHOENIX", "THEOS_")

_GENERIC_READ = 0x80000000
_FILE_READ_ATTRIBUTES = 0x0080
_SHARE_READ = 0x1
_SHARE_WRITE = 0x2
_OPEN_EXISTING = 3
_OPEN_REPARSE_POINT = 0x00200000
_BACKUP_SEMANTICS = 0x02000000
_INVALID_HANDLE = ctypes.c_void_p(-1).value
_TOKEN_DUPLICATE = 0x0002
_TOKEN_QUERY = 0x0008
_TOKEN_ELEVATION = 20
_CREATE_SUSPENDED = 0x00000004
_CREATE_NEW_CONSOLE = 0x00000010
_CREATE_UNICODE_ENVIRONMENT = 0x00000400
_CREATE_BREAKAWAY_FROM_JOB = 0x01000000
_CREATE_DEFAULT_ERROR_MODE = 0x04000000
_RESUME_FAILED = 0xFFFFFFFF


class LaunchRefusedError(Exception):
    """Nothing was created, or what was created ended before it could run."""

    def __init__(self, reason: Refusal) -> None:
        super().__init__(reason.value)
        self.reason = reason


class LaunchUnknownError(Exception):
    """A process was created, and it was not seen to end."""


class _StartupInfo(ctypes.Structure):
    _fields_ = [
        ("cb", wintypes.DWORD),
        ("lpReserved", wintypes.LPWSTR),
        ("lpDesktop", wintypes.LPWSTR),
        ("lpTitle", wintypes.LPWSTR),
        ("dwX", wintypes.DWORD),
        ("dwY", wintypes.DWORD),
        ("dwXSize", wintypes.DWORD),
        ("dwYSize", wintypes.DWORD),
        ("dwXCountChars", wintypes.DWORD),
        ("dwYCountChars", wintypes.DWORD),
        ("dwFillAttribute", wintypes.DWORD),
        ("dwFlags", wintypes.DWORD),
        ("wShowWindow", wintypes.WORD),
        ("cbReserved2", wintypes.WORD),
        ("lpReserved2", ctypes.c_void_p),
        ("hStdInput", wintypes.HANDLE),
        ("hStdOutput", wintypes.HANDLE),
        ("hStdError", wintypes.HANDLE),
    ]


class _ProcessInformation(ctypes.Structure):
    _fields_ = [
        ("hProcess", wintypes.HANDLE),
        ("hThread", wintypes.HANDLE),
        ("dwProcessId", wintypes.DWORD),
        ("dwThreadId", wintypes.DWORD),
    ]


_KERNEL32 = ctypes.WinDLL("kernel32", use_last_error=True)
_ADVAPI32 = ctypes.WinDLL("advapi32", use_last_error=True)
_USERENV = ctypes.WinDLL("userenv", use_last_error=True)


def _declare(library: ctypes.WinDLL, name: str, result: object, *arguments: object) -> None:
    function = getattr(library, name)
    function.restype = result
    function.argtypes = arguments


_BOOL, _DWORD, _HANDLE = wintypes.BOOL, wintypes.DWORD, wintypes.HANDLE
_POINTER, _TEXT = ctypes.c_void_p, wintypes.LPCWSTR
_declare(_KERNEL32, "CloseHandle", _BOOL, _HANDLE)
_declare(
    _KERNEL32,
    "CreateFileW",
    _HANDLE,
    *(_TEXT, _DWORD, _DWORD, _POINTER, _DWORD, _DWORD, _HANDLE),
)
_declare(
    _KERNEL32, "GetFinalPathNameByHandleW", _DWORD, _HANDLE, wintypes.LPWSTR, _DWORD, _DWORD
)
_declare(_KERNEL32, "GetCurrentProcess", _HANDLE)
_declare(
    _KERNEL32,
    "CreateProcessW",
    _BOOL,
    *(_TEXT, wintypes.LPWSTR, _POINTER, _POINTER, _BOOL, _DWORD, _POINTER, _TEXT),
    *(_POINTER, ctypes.POINTER(_ProcessInformation)),
)
_declare(
    _KERNEL32,
    "QueryFullProcessImageNameW",
    _BOOL,
    *(_HANDLE, _DWORD, wintypes.LPWSTR, ctypes.POINTER(_DWORD)),
)
_declare(
    _KERNEL32, "GetProcessTimes", _BOOL, _HANDLE, *(ctypes.POINTER(wintypes.FILETIME),) * 4
)
_declare(_KERNEL32, "ResumeThread", _DWORD, _HANDLE)
_declare(_KERNEL32, "TerminateProcess", _BOOL, _HANDLE, wintypes.UINT)
_declare(_KERNEL32, "WaitForSingleObject", _DWORD, _HANDLE, _DWORD)
_declare(_ADVAPI32, "OpenProcessToken", _BOOL, _HANDLE, _DWORD, ctypes.POINTER(_HANDLE))
_declare(
    _ADVAPI32,
    "GetTokenInformation",
    _BOOL,
    *(_HANDLE, ctypes.c_int, _POINTER, _DWORD, ctypes.POINTER(_DWORD)),
)
_declare(_USERENV, "CreateEnvironmentBlock", _BOOL, ctypes.POINTER(_POINTER), _HANDLE, _BOOL)
_declare(_USERENV, "DestroyEnvironmentBlock", _BOOL, _POINTER)


def launch_program(
    executable: str,
    working_directory: str,
    sha256: str,
    *,
    still_ordered: Callable[[], bool],
) -> CreatedProcess:
    """Create the process once, or raise with what is known. This never tries again."""

    with _own_token() as token:
        if _is_elevated(token) is not False:
            raise LaunchRefusedError(Refusal.ELEVATED)
        environment = _user_environment(token)
    # Until the process exists, nobody can write, rename, or delete the file or its folder.
    with _held(executable, directory=False) as program, _held(working_directory, directory=True):
        if _digest(program) != sha256:
            raise LaunchRefusedError(Refusal.FILE_CHANGED)
        if not still_ordered():
            raise LaunchRefusedError(Refusal.ORDER_REFUSED)
        return _create(executable, working_directory, environment)


def _create(executable: str, working_directory: str, environment: str) -> CreatedProcess:
    startup = _StartupInfo()
    startup.cb = ctypes.sizeof(startup)
    created = _ProcessInformation()
    if not _KERNEL32.CreateProcessW(
        executable,
        ctypes.create_unicode_buffer(f'"{executable}"'),
        None,
        None,
        False,
        _CREATE_SUSPENDED
        | _CREATE_NEW_CONSOLE
        | _CREATE_UNICODE_ENVIRONMENT
        | _CREATE_BREAKAWAY_FROM_JOB
        | _CREATE_DEFAULT_ERROR_MODE,
        ctypes.create_unicode_buffer(environment),
        working_directory,
        ctypes.byref(startup),
        ctypes.byref(created),
    ):
        raise LaunchRefusedError(Refusal.START_FAILED)
    try:
        creation_time = _creation_time(created.hProcess)
        # Windows can be configured to start another program in place of this one.
        if (
            creation_time is None
            or not _same_path(_image(created.hProcess), executable)
            or _KERNEL32.ResumeThread(created.hThread) == _RESUME_FAILED
        ):
            _end_before_running(created.hProcess)
            raise LaunchRefusedError(Refusal.START_FAILED)
        return CreatedProcess(created.dwProcessId, creation_time)
    finally:
        _KERNEL32.CloseHandle(created.hThread)
        _KERNEL32.CloseHandle(created.hProcess)


def _end_before_running(process: int) -> None:
    """End a process whose only thread never ran, and see it end."""

    _KERNEL32.TerminateProcess(process, 1)
    if _KERNEL32.WaitForSingleObject(process, _END_WAIT_MS) != 0:
        raise LaunchUnknownError


def _creation_time(process: int) -> int | None:
    times = [wintypes.FILETIME() for _ in range(4)]
    if not _KERNEL32.GetProcessTimes(process, *(ctypes.byref(value) for value in times)):
        return None
    return times[0].dwHighDateTime << 32 | times[0].dwLowDateTime


def _image(process: int) -> str:
    name = ctypes.create_unicode_buffer(32_768)
    size = wintypes.DWORD(len(name))
    if not _KERNEL32.QueryFullProcessImageNameW(process, 0, name, ctypes.byref(size)):
        return ""
    return name.value


@contextmanager
def _held(path: str, *, directory: bool) -> Iterator[int]:
    """Hold exactly this path. A link, or a name that leads somewhere else, is refused."""

    handle = _KERNEL32.CreateFileW(
        path,
        _FILE_READ_ATTRIBUTES if directory else _GENERIC_READ,
        # Other programs may keep working inside the folder. Nobody may change the program.
        _SHARE_READ | _SHARE_WRITE if directory else _SHARE_READ,
        None,
        _OPEN_EXISTING,
        _OPEN_REPARSE_POINT | (_BACKUP_SEMANTICS if directory else 0),
        None,
    )
    if handle == _INVALID_HANDLE:
        raise LaunchRefusedError(Refusal.FILE_UNAVAILABLE)
    descriptor = msvcrt.open_osfhandle(handle, os.O_RDONLY | os.O_BINARY)
    try:
        information = os.fstat(descriptor)
        expected = stat.S_ISDIR if directory else stat.S_ISREG
        if (
            not expected(information.st_mode)
            or information.st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT
            or not _same_path(_final_path(handle), path)
        ):
            raise LaunchRefusedError(Refusal.FILE_UNAVAILABLE)
        yield descriptor
    finally:
        os.close(descriptor)


def _final_path(handle: int) -> str:
    name = ctypes.create_unicode_buffer(32_768)
    size = _KERNEL32.GetFinalPathNameByHandleW(handle, name, len(name), 0)
    return name.value.removeprefix("\\\\?\\") if 0 < size < len(name) else ""


def _same_path(found: str, expected: str) -> bool:
    return bool(found) and os.path.normcase(found) == os.path.normcase(expected)


def _digest(descriptor: int) -> str:
    digest = hashlib.sha256()
    size = 0
    try:
        while chunk := os.read(descriptor, _READ_CHUNK_BYTES):
            size += len(chunk)
            if size > MAX_PROGRAM_BYTES:
                raise LaunchRefusedError(Refusal.FILE_UNAVAILABLE)
            digest.update(chunk)
    except OSError:
        raise LaunchRefusedError(Refusal.FILE_UNAVAILABLE) from None
    return digest.hexdigest()


@contextmanager
def _own_token() -> Iterator[int]:
    token = wintypes.HANDLE()
    if not _ADVAPI32.OpenProcessToken(
        _KERNEL32.GetCurrentProcess(), _TOKEN_QUERY | _TOKEN_DUPLICATE, ctypes.byref(token)
    ):
        raise LaunchRefusedError(Refusal.START_FAILED)
    try:
        yield token
    finally:
        _KERNEL32.CloseHandle(token)


def _is_elevated(token: int) -> bool | None:
    """Return whether this process runs elevated, or None when Windows does not say."""

    elevated, returned = wintypes.DWORD(), wintypes.DWORD()
    if not _ADVAPI32.GetTokenInformation(
        token,
        _TOKEN_ELEVATION,
        ctypes.byref(elevated),
        ctypes.sizeof(elevated),
        ctypes.byref(returned),
    ):
        return None
    return bool(elevated.value)


def _user_environment(token: int) -> str:
    """Return what Windows gives to a new program of this user, and nothing from this process."""

    block = ctypes.c_void_p()
    if not _USERENV.CreateEnvironmentBlock(ctypes.byref(block), token, False):
        raise LaunchRefusedError(Refusal.START_FAILED)
    try:
        variables = []
        address = block.value or 0
        while text := ctypes.wstring_at(address):
            address += ctypes.sizeof(ctypes.c_wchar) * (len(text) + 1)
            if not text.upper().startswith(_REMOVED_VARIABLES):
                variables.append(text)
    finally:
        _USERENV.DestroyEnvironmentBlock(block)
    return "".join(f"{text}\0" for text in variables) + "\0"
