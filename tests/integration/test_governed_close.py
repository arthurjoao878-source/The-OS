"""An order to close, carried out on real windows of a program that was made for these tests.

The windows are on a desktop of their own, which nobody sees. No window of the user is there.
"""

from __future__ import annotations

import ctypes
import hashlib
import io
import json
import subprocess
import sys
import time
from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from ctypes import wintypes
from pathlib import Path
from uuid import uuid4

import pytest
import win32api
import win32con
import win32event
import win32process
import win32security
import win32service
from test_governed_executor import KEY, SESSION, SOURCE, Child, _canonical, _frame, _signed

from theos.governed import close, executor
from theos.governed.launch import CreatedProcess
from theos.governed.protocol import (
    Refusal,
    Session,
    SessionEndedError,
    WindowTarget,
    read_message,
)

PROTOCOL = "phoenix.governed-executor.v2"
PROGRAM = Path(__file__).with_name("window_program.py")
INTERPRETERS = Path(sys.base_exec_prefix)
COMMAND = (0x0112, 0xF060)  # WM_SYSCOMMAND with SC_CLOSE, like a click on the X.
ANY_WINDOW = WindowTarget(1, 2, 3, 4, "a" * 64, "b" * 64)
# The first lines of a program that has to see the desktop of the tests.
ENTER = (
    "import ctypes, runpy, sys\n"
    "user32 = ctypes.WinDLL('user32')\n"
    "user32.OpenDesktopW.restype = ctypes.c_void_p\n"
    "user32.SetThreadDesktop.argtypes = [ctypes.c_void_p]\n"
    "desktop = user32.OpenDesktopW(sys.argv[1], 0, False, 0x10000000)\n"
    "assert user32.SetThreadDesktop(desktop)\n"
)


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-16-le", "surrogatepass")).hexdigest()


class Desktop:
    """A separate Windows desktop, with test programs in it."""

    def __init__(self) -> None:
        self.name = f"the-hands-test-{uuid4().hex}"
        self.programs: list[Program] = []
        # A program with less permission may enter too, because one test needs that.
        attributes = win32security.SECURITY_ATTRIBUTES()
        attributes.SECURITY_DESCRIPTOR = (
            win32security.ConvertStringSecurityDescriptorToSecurityDescriptor(
                "D:(A;;GA;;;WD)S:(ML;;NW;;;LW)", win32security.SDDL_REVISION_1
            )
        )
        self._desktop = win32service.CreateDesktop(self.name, 0, win32con.GENERIC_ALL, attributes)

    def start(self, interpreter: str = "python.exe") -> Program:
        program = Program(self.name, INTERPRETERS / interpreter)
        self.programs.append(program)
        return program

    def inside[T](self, work: Callable[[], T]) -> T:
        """Work in a new thread, because a thread belongs to one desktop."""

        with ThreadPoolExecutor(1, initializer=self._desktop.SetThreadDesktop) as thread:
            return thread.submit(work).result(30)

    def close(self) -> None:
        for program in self.programs:
            program.end()
        self._desktop.CloseDesktop()


class Program:
    def __init__(self, desktop: str, file: Path) -> None:
        self.file = file
        self._process = subprocess.Popen(
            [str(file), "-I", "-B", str(PROGRAM), desktop],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            text=True,
            creationflags=subprocess.CREATE_NO_WINDOW,
        )

    def ask(self, action: str, window: int | None = None, **values: object) -> dict[str, object]:
        assert self._process.stdin is not None and self._process.stdout is not None
        self._process.stdin.write(json.dumps({"do": action, "window": window, **values}) + "\n")
        self._process.stdin.flush()
        return json.loads(self._process.stdout.readline())

    def window(self, title: str, **values: object) -> WindowTarget:
        """Make one window, and return the target that a person would approve."""

        made = self.ask("create", title=title, **values)
        self.ask("received")
        return WindowTarget(
            made["window"],
            made["thread"],
            made["process"],
            made["creation_time"],
            _sha256(str(values.get("kind", "TheHandsTestWindow"))),
            _sha256(title),
        )

    def received(self) -> list[tuple[int, int]]:
        """Return what came from another program since the last time."""

        time.sleep(0.1)
        return [(message, value) for message, value in self.ask("received")["value"]]

    def exists(self, target: WindowTarget) -> bool:
        return bool(self.ask("exists", target.number)["value"])

    def end(self) -> None:
        self._process.kill()
        self._process.communicate()


@pytest.fixture
def desktop() -> Iterator[Desktop]:
    created = Desktop()
    try:
        yield created
    finally:
        created.close()


@pytest.fixture
def governed(governed_mode_setting: Path) -> Path:
    governed_mode_setting.write_bytes(b"on")
    return governed_mode_setting


def _close(
    desktop: Desktop,
    program: Program | Path,
    target: WindowTarget,
    still_ordered: Callable[[], bool] = lambda: True,
) -> Refusal | None:
    file = program if isinstance(program, Path) else program.file
    return desktop.inside(
        lambda: close.close_window(str(file), target, still_ordered=still_ordered)
    )


# The window


def test_exactly_the_approved_window_is_asked_once(desktop: Desktop) -> None:
    program = desktop.start()
    first, second = program.window("notes.txt"), program.window("notes.txt")

    assert _close(desktop, program, first) is None
    assert program.received() == [COMMAND]
    assert not program.exists(first) and program.exists(second)
    # What was approved is gone, and nothing takes its place.
    assert _close(desktop, program, first) is Refusal.WINDOW_CHANGED
    assert program.received() == [] and program.exists(second)


def test_window_that_stays_open_is_not_asked_again(desktop: Desktop) -> None:
    program = desktop.start()
    target = program.window("stays")
    program.ask("stay", target.number)

    assert _close(desktop, program, target) is None
    assert program.received() == [COMMAND]
    assert program.exists(target)


def test_minimized_window_and_unusual_titles_are_the_same_window(desktop: Desktop) -> None:
    program = desktop.start()
    for title in ("", "a\u00e7\u00e3o \U0001f600", "half \ud83d", "x" * 1_023):
        target = program.window(title)
        program.ask("minimize", target.number)
        program.received()
        assert _close(desktop, program, target) is None, ascii(title)
        assert program.received() == [COMMAND]
        assert not program.exists(target)


@pytest.mark.parametrize(
    "field", ["number", "thread", "process", "creation_time", "class_sha256", "title_sha256"]
)
def test_any_other_value_is_another_window(desktop: Desktop, field: str) -> None:
    program = desktop.start()
    target, other = program.window("notes.txt"), program.window("other")
    values = {name: getattr(target, name) for name in WindowTarget.__slots__}
    if field == "number":
        values["number"] = other.number
    elif field.endswith("sha256"):
        values[field] = "0" * 64
    else:
        values[field] += 1

    assert _close(desktop, program, WindowTarget(**values)) is Refusal.WINDOW_CHANGED
    assert program.received() == [] and program.exists(target) and program.exists(other)


@pytest.mark.parametrize("change", ["title", "hide", "destroy"])
def test_window_that_changed_after_the_approval_is_not_asked(desktop: Desktop, change: str) -> None:
    program = desktop.start()
    target = program.window("notes.txt")
    program.ask(change, target.number, title="*notes.txt")
    program.received()

    assert _close(desktop, program, target) is Refusal.WINDOW_CHANGED
    assert program.received() == []


def test_what_is_not_a_window_for_a_person_is_not_asked(desktop: Desktop) -> None:
    program = desktop.start()
    main = program.window("main")
    tip = program.window("tip", extended=0x80)
    dialog = program.window("dialog", owner=main.number)

    assert _close(desktop, program, tip) is Refusal.WINDOW_CHANGED
    assert _close(desktop, program, dialog) is Refusal.WINDOW_CHANGED
    program.ask("hide", main.number)
    program.received()
    assert _close(desktop, program, dialog) is None
    assert program.received() == [COMMAND]


def test_window_of_another_desktop_is_not_asked(desktop: Desktop, monkeypatch) -> None:
    program = desktop.start()
    target = program.window("elsewhere")

    def cloaked(_window: int, attribute: int, value: object, _size: int) -> int:
        assert attribute == 14
        value._obj.value = 2
        return 0

    monkeypatch.setattr(close._DWMAPI, "DwmGetWindowAttribute", cloaked)
    assert _close(desktop, program, target) is Refusal.WINDOW_CHANGED
    assert program.received() == []


def test_window_of_another_program_is_protected_and_its_title_is_not_read(
    desktop: Desktop, monkeypatch
) -> None:
    program, other = desktop.start(), desktop.start("pythonw.exe")
    target = other.window("private")
    monkeypatch.setattr(close, "_text", lambda *_: pytest.fail("a text was read"))

    assert _close(desktop, program, target) is Refusal.WINDOW_PROTECTED
    assert other.received() == []


@pytest.mark.parametrize(
    "kind",
    ["ConsoleWindowClass", "PseudoConsoleWindow", "Progman", "WorkerW", "Shell_TrayWnd"]
    + ["Shell_SecondaryTrayWnd"],
)
def test_console_and_parts_of_the_desktop_are_protected(desktop: Desktop, kind: str) -> None:
    program = desktop.start()
    target = program.window("part", kind=kind)

    assert _close(desktop, program, target) is Refusal.WINDOW_PROTECTED
    assert program.received() == []


def test_window_with_an_open_question_is_not_asked(desktop: Desktop) -> None:
    program = desktop.start()
    target = program.window("asking")
    program.ask("disable", target.number)
    program.received()

    assert _close(desktop, program, target) is Refusal.QUESTION_OPEN
    assert program.received() == []
    program.ask("enable", target.number)
    program.received()
    assert _close(desktop, program, target) is None


def test_program_that_stopped_answering_is_not_asked_and_does_not_delay(desktop: Desktop) -> None:
    program = desktop.start()
    target = program.window("stuck")
    program.ask("stop answering")

    window = wintypes.HWND(target.number)
    limit = time.monotonic() + 20
    while not desktop.inside(lambda: ctypes.windll.user32.IsHungAppWindow(window)):
        assert time.monotonic() < limit
        time.sleep(0.25)
    before = time.monotonic()
    assert _close(desktop, program, target) is Refusal.WINDOW_NOT_RESPONDING
    assert time.monotonic() - before < 1


@pytest.mark.parametrize(
    ("theirs", "own", "expected"),
    [
        (0x2000, 0x2000, None),
        (0x1000, 0x2000, None),
        (0x2010, 0x2000, Refusal.WINDOW_PROTECTED),
        (0x3000, 0x2000, Refusal.WINDOW_PROTECTED),
        (None, 0x2000, Refusal.WINDOW_PROTECTED),
        (0x2000, None, Refusal.WINDOW_PROTECTED),
    ],
)
def test_more_permission_or_an_unknown_one_protects_a_window(
    desktop: Desktop, monkeypatch, theirs: int | None, own: int | None, expected: Refusal | None
) -> None:
    program = desktop.start()
    target = program.window("window")
    this_process = ctypes.c_void_p(-1).value
    monkeypatch.setattr(
        close, "_permission", lambda process: own if process == this_process else theirs
    )

    assert _close(desktop, program, target) is expected
    assert program.received() == ([] if expected else [COMMAND])


def test_real_executor_with_less_permission_asks_nothing(desktop: Desktop, tmp_path: Path) -> None:
    program = desktop.start()
    target = program.window("more permission")
    code = tmp_path / "low.py"
    code.write_text(
        ENTER
        + "sys.path.insert(0, sys.argv[2])\n"
        + "from theos.governed import close\n"
        + "from theos.governed.protocol import Refusal, WindowTarget\n"
        + f"target = {target!r}\n"
        + "assert close._permission(close._KERNEL32.GetCurrentProcess()) == 0x1000\n"
        + "refusal = close.close_window(sys.argv[3], target, still_ordered=lambda: True)\n"
        + "raise SystemExit(7 if refusal is Refusal.WINDOW_PROTECTED else 1)\n",
        encoding="utf-8",
    )
    command = [program.file, "-I", "-B", code, desktop.name, SOURCE, program.file]

    assert _run_with_less_permission(subprocess.list2cmdline(command)) == 7
    assert program.received() == [] and program.exists(target)


def _run_with_less_permission(command: str) -> int:
    rights = win32con.TOKEN_DUPLICATE | win32con.TOKEN_QUERY | win32con.TOKEN_ASSIGN_PRIMARY
    own = win32security.OpenProcessToken(win32api.GetCurrentProcess(), rights)
    less = win32security.DuplicateTokenEx(
        own,
        win32security.SecurityAnonymous,
        win32con.MAXIMUM_ALLOWED,
        win32security.TokenPrimary,
        None,
    )
    label = win32security.CreateWellKnownSid(win32security.WinLowLabelSid, None)
    win32security.SetTokenInformation(
        less, win32security.TokenIntegrityLevel, (label, win32security.SE_GROUP_INTEGRITY)
    )
    process, *_ = win32process.CreateProcessAsUser(
        *(less, None, command, None, None, False, win32con.CREATE_NO_WINDOW, None, None),
        win32process.STARTUPINFO(),
    )
    assert win32event.WaitForSingleObject(process, 20_000) == win32event.WAIT_OBJECT_0
    return win32process.GetExitCodeProcess(process)


def test_order_that_ran_out_during_the_reading_asks_nothing(desktop: Desktop) -> None:
    program = desktop.start()
    target = program.window("window")

    assert _close(desktop, program, target, lambda: False) is Refusal.ORDER_REFUSED
    assert program.received() == [] and program.exists(target)


def test_command_that_windows_refuses_is_not_repeated(desktop: Desktop, monkeypatch) -> None:
    program = desktop.start()
    target = program.window("window")
    sent: list[tuple[int, int, int, int]] = []
    monkeypatch.setattr(close._USER32, "PostMessageW", lambda *values: sent.append(values) or 0)

    assert _close(desktop, program, target) is Refusal.WINDOWS_REFUSED
    assert sent == [(target.number, *COMMAND, 0)]


# The session


def _opening(program: Path, **changes: object) -> dict[str, object]:
    return {
        "type": "open",
        "protocol": PROTOCOL,
        "session": SESSION,
        "key": KEY.hex(),
        "catalogue": [
            {
                "application": "probe",
                "executable": str(program),
                "working_directory": str(program.parent),
                "actions": ["close_window", "launch"],
            }
        ],
    } | changes


def _order(target: WindowTarget = ANY_WINDOW, number: int = 1, **changes: object) -> dict:
    return {
        "type": "order",
        "session": SESSION,
        "number": number,
        "action": "close_window",
        "application": "probe",
        "window": {name: getattr(target, name) for name in WindowTarget.__slots__},
        "expires_at_ms": int(time.time() * 1_000) + 15_000,
    } | changes


def _launch_order(number: int = 1, **changes: object) -> dict[str, object]:
    order = _order(number=number, action="launch", sha256="c" * 64) | changes
    return {name: value for name, value in order.items() if name != "window"}


def _sign(message: dict[str, object], **options: object) -> dict[str, object]:
    return _signed(message, **({"version": "v2"} | options))


def _run(*messages: object) -> tuple[list[dict[str, object]], bool]:
    """Run one session in memory. Return its answers and whether it left normally."""

    target = io.BytesIO()
    try:
        normal = executor.run(io.BytesIO(b"".join(map(_frame, messages))), target) == 0
    except SessionEndedError:
        normal = False
    target.seek(0)
    answers = []
    while (data := read_message(target)) is not None:
        envelope = json.loads(data)
        assert envelope == _sign(envelope["message"])
        answers.append(envelope["message"])
    return answers, normal


def _said(answer: dict[str, object]) -> tuple[object, object, object]:
    return answer["number"], answer["outcome"], answer["reason"]


@pytest.fixture
def effects(monkeypatch, governed: Path) -> list[object]:
    """Note what would be done, in the place of doing it."""

    noted: list[object] = []

    def note_close(executable: str, target: WindowTarget, *, still_ordered) -> Refusal | None:
        if not still_ordered():
            return Refusal.ORDER_REFUSED
        noted.append((executable, target))
        return None

    def note_launch(executable: str, *_values: object, **_options: object) -> CreatedProcess:
        noted.append(executable)
        return CreatedProcess(1, 1)

    monkeypatch.setattr(executor, "close_window", note_close)
    monkeypatch.setattr(executor, "launch_program", note_launch)
    return noted


FILE = Path(r"C:\Programs\probe.exe")


def test_closing_messages_match_the_ones_that_phoenix_writes() -> None:
    """These were produced by the code of Phoenix. Version 1 has a test of its own."""

    opening = (
        rb'{"catalogue":[{"actions":["launch"],"application":"caf-1","executable":'
        rb'"C:\\Programas\\Caf\u00e9\\a.exe","working_directory":"C:\\Programas\\Caf\u00e9"},'
        rb'{"actions":["close_window","launch"],"application":"notepad","executable":'
        rb'"C:\\Windows\\System32\\notepad.exe","working_directory":"C:\\Windows\\System32"},'
        rb'{"actions":["close_window"],"application":"viewer","executable":'
        rb'"D:\\Viewer\\viewer.exe","working_directory":"D:\\Viewer"}],'
        rb'"key":"000102030405060708090a0b0c0d0e0f101112131415161718191a1b1c1d1e1f",'
        rb'"protocol":"phoenix.governed-executor.v2",'
        rb'"session":"00000000-0000-4000-8000-000000000001","type":"open"}'
    )
    session = Session(opening)
    ready = json.loads(session.ready(governed=True))
    assert ready["message"]["protocol"] == PROTOCOL
    assert ready["signature"] == "612a270573b6fb01a28ea44ce96863c8db13fec5415bf8bf83a93fa712d72218"

    title = _sha256("a\u00e7\u00e3o \U0001f600 \u2013 Bloco de Notas")
    order = session.receive(
        b'{"message":{"action":"close_window","application":"notepad",'
        b'"expires_at_ms":1234567890123,"number":1,'
        b'"session":"00000000-0000-4000-8000-000000000001","type":"order","window":{'
        b'"class_sha256":"095aa2b65f423ed7b6ead93c43a323eac50aea795133e0573ce992c666efe58b",'
        b'"creation_time":134000000000000000,"number":66052,"process":1234,"thread":4321,'
        b'"title_sha256":"' + title.encode() + b'"}},"signature":'
        b'"3998ab5edfe51c6a6c1bca885557f7414bb0670110210e3ac1c5f9e8e7580c4b"}'
    )
    assert order is not None and order.application is not None
    assert order.application.executable == r"C:\Windows\System32\notepad.exe"
    assert order.window == WindowTarget(
        66_052, 4_321, 1_234, 134_000_000_000_000_000, _sha256("Notepad"), title
    )
    requested = json.loads(session.requested(1))["signature"]
    assert requested == "34f40ad1f595abaf3eabc0b6472001ada3d171eb9677d941943324a416e3eb2f"
    refused = json.loads(session.not_requested(1, Refusal.QUESTION_OPEN))["signature"]
    assert refused == "ef46e7b6d45b4b47d14d788a92ea3c83a235745544b256bc5d6780cc2fc1c4e9"

    order = session.receive(
        b'{"message":{"action":"launch","application":"notepad","expires_at_ms":1234567890123,'
        b'"number":2,"session":"00000000-0000-4000-8000-000000000001",'
        b'"sha256":"abababababababababababababababababababababababababababababababab",'
        b'"type":"order"},"signature":'
        b'"440602180815cc2e2480a32762ad32af708817d3e8b6919cee616870e22d37ef"}'
    )
    assert order is not None and order.window is None and order.sha256 == "ab" * 32
    closing = (
        b'{"message":{"session":"00000000-0000-4000-8000-000000000001","type":"close"},"signature":'
        b'"d65a064391bf9e99820fe4b7f6ea9cb36e31842b6d9e7cc59f455688102d8d7e"}'
    )
    assert session.receive(closing) is None


def test_whole_entrypoint_asks_a_real_window(desktop: Desktop, tmp_path: Path) -> None:
    program = desktop.start()
    first, second = program.window("first"), program.window("second")
    entry = tmp_path / "entry.py"
    entry.write_text(
        ENTER + "sys.argv = sys.argv[2:]\nrunpy.run_path(sys.argv[0], run_name='__main__')\n"
    )
    child = Child(tmp_path / "local", version="v2", prelude=(str(entry), desktop.name))
    try:
        ready = child.ask(_opening(program.file))
        assert ready is not None and (ready["protocol"], ready["governed"]) == (PROTOCOL, True)

        answer = child.ask(_sign(_order(first)))
        assert answer is not None
        assert (*_said(answer), answer["process"]) == (1, "requested", None, None)
        assert program.received() == [COMMAND]
        assert not program.exists(first) and program.exists(second)

        # Used once, the same order has no other effect, and neither has one with the mode off.
        repeated = child.ask(_sign(_order(second)))
        assert repeated is not None and _said(repeated) == (1, "not_requested", "order_refused")
        child.setting.write_bytes(b"off")
        late = child.ask(_sign(_order(second, 2)))
        assert late is not None and _said(late) == (2, "not_requested", "order_refused")
        assert program.received() == [] and program.exists(second)
        child.setting.write_bytes(b"on")
        last = child.ask(_sign(_order(second, 3)))
        assert last is not None and _said(last) == (3, "requested", None)

        child.send(_sign({"type": "close", "session": SESSION}))
        assert child.answer() is None
    finally:
        assert child.end() == 0


def test_reason_of_a_refusal_reaches_phoenix(desktop: Desktop, governed: Path) -> None:
    program = desktop.start()
    target = program.window("asking")
    program.ask("disable", target.number)
    answers, normal = desktop.inside(lambda: _run(_opening(program.file), _sign(_order(target))))

    assert normal and _said(answers[1]) == (1, "not_requested", "question_open")


def test_both_actions_use_one_count_and_answer_in_their_own_words(effects: list[object]) -> None:
    answers, normal = _run(
        _opening(FILE),
        _sign(_order(number=1)),
        _sign(_launch_order(number=2)),
        _sign(_order(number=2)),
        _sign(_launch_order(number=2)),
        _sign(_order(number=3)),
    )
    assert normal
    assert [_said(answer) for answer in answers[1:]] == [
        (1, "requested", None),
        (2, "created", None),
        (2, "not_requested", "order_refused"),
        (2, "not_created", "order_refused"),
        (3, "requested", None),
    ]
    assert effects == [(str(FILE), ANY_WINDOW), str(FILE), (str(FILE), ANY_WINDOW)]


@pytest.mark.parametrize("actions", [["close_window"], ["launch"]])
def test_program_receives_only_the_actions_of_its_list(
    effects: list[object], actions: list[str]
) -> None:
    opening = _opening(FILE)
    opening["catalogue"][0]["actions"] = actions  # type: ignore[index]
    answers, _ = _run(opening, _sign(_order(number=1)), _sign(_launch_order(number=2)))

    outcomes = [answer["outcome"] for answer in answers[1:]]
    if actions == ["launch"]:
        assert outcomes == ["not_requested", "created"] and effects == [str(FILE)]
    else:
        assert outcomes == ["requested", "not_created"]
        assert effects == [(str(FILE), ANY_WINDOW)]


@pytest.mark.parametrize(
    "changes",
    [
        {"application": "other"},
        {"expires_at_ms": 0},
        {"expires_at_ms": int(time.time() * 1_000) - 1},
        {"expires_at_ms": int(time.time() * 1_000) + 3_600_000},
        {"number": 2},
        {"number": 0},
    ],
)
def test_order_to_close_that_is_not_current_or_not_known_is_refused(
    effects: list[object], changes: dict[str, object]
) -> None:
    answers, normal = _run(_opening(FILE), _sign(_order(**changes)))
    assert normal and effects == []
    assert (answers[1]["outcome"], answers[1]["reason"]) == ("not_requested", "order_refused")


def test_mode_off_is_reported_and_no_window_is_asked(effects: list[object], governed: Path) -> None:
    governed.write_bytes(b"off")
    answers, _ = _run(_opening(FILE), _sign(_order()))
    assert answers[0]["governed"] is False
    assert _said(answers[1]) == (1, "not_requested", "order_refused")
    assert effects == []


def test_version_1_does_not_know_how_to_close(effects: list[object]) -> None:
    opening = _opening(FILE, protocol="phoenix.governed-executor.v1")
    source = io.BytesIO(_frame(opening))
    with pytest.raises(SessionEndedError):  # Its catalogue has no actions.
        executor.run(source, io.BytesIO())
    del opening["catalogue"][0]["actions"]  # type: ignore[attr-defined,index]
    source = io.BytesIO(_frame(opening) + _frame(_signed(_order())))
    with pytest.raises(SessionEndedError):
        executor.run(source, io.BytesIO())
    assert effects == []


@pytest.mark.parametrize(
    "actions",
    [
        None, "launch", [], ["open"], ["launch", "close_window"], ["launch", "launch"],
        ["close_window", "launch", "type_text"], [["launch"]], {"launch": True},
    ],
)  # fmt: skip
def test_catalogue_says_exactly_what_each_program_allows(
    effects: list[object], actions: object
) -> None:
    opening = _opening(FILE)
    opening["catalogue"][0]["actions"] = actions  # type: ignore[index]
    assert _run(opening, _sign(_order())) == ([], False)
    del opening["catalogue"][0]["actions"]  # type: ignore[attr-defined,index]
    assert _run(opening, _sign(_order())) == ([], False)
    assert effects == []


WINDOW = _order()["window"]


@pytest.mark.parametrize(
    "window",
    [
        None, [], "1", {}, WINDOW | {"title": "notes.txt"},
        {name: value for name, value in WINDOW.items() if name != "thread"},
        *(
            WINDOW | {name: value}
            for name in ("number", "thread", "process", "creation_time")
            for value in (0, -1, True, "1", None, 2**64)
        ),
        *(WINDOW | {name: 2**32} for name in ("thread", "process")),
        *(
            WINDOW | {name: value}
            for name in ("class_sha256", "title_sha256")
            for value in ("", "A" * 64, "a" * 63, "a" * 64 + "\n", 1, None)
        ),
    ],
)  # fmt: skip
def test_window_that_is_not_exact_ends_the_session(effects: list[object], window: object) -> None:
    answers, normal = _run(_opening(FILE), _sign(_order(window=window)), _sign(_order()))
    assert not normal and len(answers) == 1 and effects == []


@pytest.mark.parametrize(
    "change",
    ["version 1", "other key", "altered", "both", "digest", "window to launch", "action list"]
    + ["fraction", "more fields"],
)
def test_message_that_is_not_exact_ends_the_session(effects: list[object], change: str) -> None:
    order = _order()
    message: object
    match change:
        case "version 1":
            message = _signed(order)
        case "other key":
            message = _sign(order, key=b"x" * 32)
        case "altered":
            message = _sign(order) | {"message": order | {"application": "other"}}
        case "both":
            message = _sign(order | {"sha256": "c" * 64})
        case "digest":
            message = _sign(_launch_order(action="close_window"))
        case "window to launch":
            message = _sign(order | {"action": "launch"})
        case "action list":
            message = _sign(order | {"action": ["close_window"]})
        case "fraction":
            message = _canonical(_sign(order)).replace(b'"thread":2', b'"thread":2.0', 1)
        case "more fields":
            message = _sign(order | {"force": True})
    answers, normal = _run(_opening(FILE), message, _sign(_order()))
    assert not normal and len(answers) == 1 and effects == []


def test_unknown_action_of_version_2_is_refused(effects: list[object]) -> None:
    answers, normal = _run(_opening(FILE), _sign(_launch_order(action="type_text")))
    assert normal and _said(answers[1]) == (1, "not_created", "order_refused")
    assert effects == []
