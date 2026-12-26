"""The executor entrypoint as a real child process, with a small program built for these tests.

The test speaks the protocol by itself. No Phoenix code and no program of the user is involved.
"""

from __future__ import annotations

import hashlib
import hmac
import io
import json
import os
import shutil
import subprocess
import sys
import threading
import time
from collections.abc import Iterator
from ctypes import WinDLL, wintypes
from pathlib import Path

import psutil
import pytest
import win32job

from theos.governed import executor, launch
from theos.governed.launch import LaunchRefusedError, LaunchUnknownError, launch_program
from theos.governed.protocol import Refusal, Session, SessionEndedError, read_message

SOURCE = Path(__file__).resolve().parents[2] / "src"
KEY = bytes(range(32))
SESSION = "00000000-0000-4000-8000-000000000001"
PROTOCOL = "phoenix.governed-executor.v1"
CSC = Path(os.environ["SystemRoot"]) / "Microsoft.NET/Framework64/v4.0.30319/csc.exe"

# It writes what it received beside itself, and then stays while the file "stay" exists.
PROBE = r"""
using System; using System.Collections; using System.IO; using System.Threading;
static class Probe {
    static void Main(string[] arguments) {
        string folder = AppDomain.CurrentDomain.BaseDirectory;
        using (var writer = new StreamWriter(Path.Combine(folder, "report.new"))) {
            writer.WriteLine("arguments=" + arguments.Length);
            writer.WriteLine("line=" + Environment.CommandLine);
            writer.WriteLine("folder=" + Environment.CurrentDirectory);
            foreach (DictionaryEntry item in Environment.GetEnvironmentVariables())
                writer.WriteLine("env:" + item.Key + "=" + item.Value);
        }
        File.Move(Path.Combine(folder, "report.new"), Path.Combine(folder, "report.txt"));
        for (int i = 0; i < 300 && File.Exists(Path.Combine(folder, "stay")); i++)
            Thread.Sleep(100);
        File.WriteAllText(Path.Combine(folder, "left.txt"), "yes");
    }
}
"""


def _canonical(value: object) -> bytes:
    return json.dumps(value, sort_keys=True, separators=(",", ":")).encode("ascii")


def _signed(
    message: dict[str, object], key: bytes = KEY, version: str = "v1"
) -> dict[str, object]:
    domain = f"phoenix.governed-executor.message.{version}\0".encode("ascii")
    signature = hmac.new(key, domain + _canonical(message), hashlib.sha256).hexdigest()
    return {"message": message, "signature": signature}


def _frame(value: object) -> bytes:
    data = value if isinstance(value, bytes) else _canonical(value)
    return len(data).to_bytes(4, "big") + data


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
            }
        ],
    } | changes


def _order(program: Path, number: int = 1, **changes: object) -> dict[str, object]:
    return {
        "type": "order",
        "session": SESSION,
        "number": number,
        "action": "launch",
        "application": "probe",
        "sha256": hashlib.sha256(program.read_bytes()).hexdigest(),
        "expires_at_ms": int(time.time() * 1_000) + 15_000,
    } | changes


@pytest.fixture(scope="session")
def built_probe(tmp_path_factory: pytest.TempPathFactory) -> Path:
    folder = tmp_path_factory.mktemp("probe")
    (folder / "probe.cs").write_text(PROBE, encoding="utf-8")
    subprocess.run(
        [str(CSC), "/nologo", "/target:winexe", "/out:probe.exe", "probe.cs"],
        cwd=folder,
        check=True,
        capture_output=True,
    )
    return folder / "probe.exe"


@pytest.fixture
def program(built_probe: Path, tmp_path: Path) -> Path:
    folder = tmp_path.resolve() / "Pasta do programa é"
    folder.mkdir()
    return Path(shutil.copy(built_probe, folder / "Probe.exe"))


@pytest.fixture
def governed(governed_mode_setting: Path) -> Path:
    governed_mode_setting.write_bytes(b"on")
    return governed_mode_setting


class Child:
    """The entrypoint, started with the options and the job that Phoenix uses.

    Closing the job ends every process in it. An opened program has to be outside.
    """

    def __init__(
        self,
        local_app_data: Path,
        source: Path = SOURCE,
        *,
        version: str = "v1",
        prelude: tuple[str, ...] = (),
        **variables: str,
    ) -> None:
        self.version = version
        self.setting = local_app_data / "TheOS" / "settings" / "governed-mode.txt"
        self.setting.parent.mkdir(parents=True, exist_ok=True)
        self.setting.write_bytes(b"on")
        environment = {
            name: value for name, value in os.environ.items() if not name.startswith("PYTHON")
        }
        self.process = subprocess.Popen(
            [
                sys.executable,
                *("-I", "-B", "-X", f"pycache_prefix={local_app_data / 'none'}"),
                *(*prelude, str(source / "governed_executor.py")),
            ],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            cwd=source,
            env=environment | {"LOCALAPPDATA": str(local_app_data)} | variables,
            creationflags=subprocess.CREATE_NO_WINDOW | 0x4,  # Suspended until it is in the job.
        )
        self.job = win32job.CreateJobObject(None, "")
        limits = win32job.QueryInformationJobObject(
            self.job, win32job.JobObjectExtendedLimitInformation
        )
        limits["BasicLimitInformation"]["LimitFlags"] = (
            win32job.JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE | win32job.JOB_OBJECT_LIMIT_BREAKAWAY_OK
        )
        win32job.SetInformationJobObject(
            self.job, win32job.JobObjectExtendedLimitInformation, limits
        )
        win32job.AssignProcessToJobObject(self.job, int(self.process._handle))
        psutil.Process(self.process.pid).resume()
        self.guard = threading.Timer(30, self.process.kill)
        self.guard.start()

    def send(self, value: object) -> None:
        assert self.process.stdin is not None
        self.process.stdin.write(_frame(value))
        self.process.stdin.flush()

    def answer(self) -> dict[str, object] | None:
        assert self.process.stdout is not None
        data = read_message(self.process.stdout)  # type: ignore[arg-type]
        if data is None:
            return None
        envelope = json.loads(data)
        assert envelope == _signed(envelope["message"], version=self.version)
        return envelope["message"]

    def ask(self, value: object) -> dict[str, object] | None:
        self.send(value)
        return self.answer()

    def end(self) -> int:
        assert self.process.stdin is not None
        self.process.stdin.close()
        code = self.process.wait(20)
        self.guard.cancel()
        self.job.Close()
        return code


@pytest.fixture
def child(tmp_path: Path) -> Iterator[Child]:
    started = Child(tmp_path / "local")
    yield started
    if started.process.poll() is None:
        started.end()


def _wait_for(path: Path) -> str:
    deadline = time.monotonic() + 20
    while not path.exists():
        assert time.monotonic() < deadline, path.name
        time.sleep(0.02)
    return path.read_text(encoding="utf-8")


def _never_ran(program: Path) -> bool:
    time.sleep(0.3)
    return [item.name for item in program.parent.iterdir()] == [program.name]


# The messages are the ones that Phoenix writes. These were produced by its own code.


def test_messages_match_the_ones_that_phoenix_writes() -> None:
    opening = (
        rb'{"catalogue":[{"application":"caf-1","executable":"C:\\Programas\\Caf\u00e9\\a.exe",'
        rb'"working_directory":"C:\\Programas\\Caf\u00e9"},{"application":"notepad","executable":'
        rb'"C:\\Windows\\System32\\notepad.exe","working_directory":"C:\\Windows\\System32"}],'
        rb'"key":"000102030405060708090a0b0c0d0e0f101112131415161718191a1b1c1d1e1f",'
        rb'"protocol":"phoenix.governed-executor.v1",'
        rb'"session":"00000000-0000-4000-8000-000000000001","type":"open"}'
    )
    session = Session(opening)
    assert session.same_protocol
    ready = json.loads(session.ready(governed=True))
    assert ready["signature"] == "dd0001dbfef5b1d34614593632d20f2539b17aa040b89b605105b13a62bf8e2b"
    received = session.receive(
        b'{"message":{"action":"launch","application":"notepad","expires_at_ms":1234567890123,'
        b'"number":1,"session":"00000000-0000-4000-8000-000000000001","sha256":"' + b"ab" * 32
        + b'","type":"order"},"signature":'
        b'"38a46df8296265a8ec3cd67d40c3f056cc8e3ddfc56260bdae2b8d9cc6196c24"}'
    )
    assert received is not None and received.application is not None
    assert received.application.executable == r"C:\Windows\System32\notepad.exe"
    created = json.loads(session.created(1, launch.CreatedProcess(42, 7)))
    assert (
        created["signature"] == "e9a0aa1a00426ada6ec83cb87f7cc33341237e8d4fca0aeb6dc0bc2e71b20c14"
    )
    closing = (
        b'{"message":{"session":"00000000-0000-4000-8000-000000000001","type":"close"},"signature":'
        b'"a26bf2cdf573e9019c8003e8a95ab6e804096e068b04137b6d04ae67574ec69b"}'
    )
    assert session.receive(closing) is None


# The whole entrypoint


def test_order_opens_exactly_the_program_and_it_outlives_the_executor(
    child: Child, program: Path
) -> None:
    (program.parent / "stay").touch()
    ready = child.ask(_opening(program))
    assert ready is not None
    assert ready["governed"] is True and ready["protocol"] == PROTOCOL
    assert _never_ran_beside(program, "stay")

    result = child.ask(_signed(_order(program)))
    assert result is not None
    assert (result["outcome"], result["reason"], result["number"]) == ("created", None, 1)
    identity = result["process"]
    assert isinstance(identity, dict)
    opened = psutil.Process(identity["number"])
    try:
        assert Path(opened.exe()) == program
        # Windows counts from 1601 in steps of 100 nanoseconds.
        assert identity["creation_time"] / 1e7 - 11_644_473_600 == pytest.approx(
            opened.create_time(), abs=0.01
        )
        report = _wait_for(program.parent / "report.txt").splitlines()
        assert "arguments=0" in report
        assert f'line="{program}"' in report
        assert f"folder={program.parent}" in report

        child.send(_signed({"type": "close", "session": SESSION}))
        assert child.answer() is None  # The program does not hold the pipe open.
        assert child.end() == 0
        time.sleep(0.5)
        assert opened.is_running()
    finally:
        (program.parent / "stay").unlink()
    assert _wait_for(program.parent / "left.txt") == "yes"


def _never_ran_beside(program: Path, *others: str) -> bool:
    return {item.name for item in program.parent.iterdir()} == {program.name, *others}


def test_program_receives_nothing_from_phoenix_or_from_the_session(
    tmp_path: Path, program: Path
) -> None:
    child = Child(tmp_path / "local", PHOENIX_TOKEN="x", THEOS_AI_API_KEY="x", ONLY_HERE="x")
    child.ask(_opening(program))
    result = child.ask(_signed(_order(program)))
    assert result is not None and result["outcome"] == "created"
    report = _wait_for(program.parent / "report.txt")
    names = {
        line[4:].split("=")[0].upper() for line in report.splitlines() if line.startswith("env:")
    }
    assert {"PATH", "SYSTEMROOT", "USERPROFILE", "TEMP", "LOCALAPPDATA"} <= names
    assert not any(name.startswith(("PHOENIX", "THEOS_", "ONLY_HERE")) for name in names)
    assert "__PYVENV_LAUNCHER__" not in names
    assert KEY.hex() not in report and SESSION not in report
    assert str(tmp_path / "local") not in report
    assert child.end() == 0


def test_mode_off_is_reported_and_no_order_is_carried_out(child: Child, program: Path) -> None:
    child.setting.write_bytes(b"off")
    ready = child.ask(_opening(program))
    assert ready is not None and ready["governed"] is False
    result = child.ask(_signed(_order(program)))
    assert result is not None
    assert (result["outcome"], result["reason"]) == ("not_created", "order_refused")
    assert _never_ran(program)


def test_mode_turned_off_after_the_handshake_stops_the_order(child: Child, program: Path) -> None:
    ready = child.ask(_opening(program))
    assert ready is not None and ready["governed"] is True
    child.setting.unlink()
    result = child.ask(_signed(_order(program)))
    assert result is not None and result["reason"] == "order_refused"
    assert _never_ran(program)


def test_repeated_order_has_no_second_effect(child: Child, program: Path) -> None:
    child.ask(_opening(program))
    order = _signed(_order(program))
    first, second = child.ask(order), child.ask(order)
    assert first is not None and first["outcome"] == "created"
    assert second is not None
    assert (second["outcome"], second["reason"]) == ("not_created", "order_refused")


def test_every_later_order_needs_the_next_number(child: Child, program: Path) -> None:
    child.ask(_opening(program))
    outcomes = []
    for number in (2, 1, 1, 3, 0, -1, 2):
        result = child.ask(_signed(_order(program, number)))
        assert result is not None and result["number"] == number
        outcomes.append(result["outcome"])
    refused = "not_created"
    assert outcomes == [refused, "created", refused, refused, refused, refused, "created"]


def test_changed_program_is_refused(child: Child, program: Path) -> None:
    child.ask(_opening(program))
    order = _signed(_order(program))
    with program.open("ab") as stream:
        stream.write(b"\0")
    result = child.ask(order)
    assert result is not None
    assert (result["outcome"], result["reason"]) == ("not_created", "file_changed")
    assert _never_ran(program)


@pytest.mark.parametrize(
    "changes",
    [
        {"application": "other"},
        {"action": "close_window"},
        {"expires_at_ms": 0},
        {"expires_at_ms": int(time.time() * 1_000) - 1},
        {"expires_at_ms": int(time.time() * 1_000) + 3_600_000},
    ],
)
def test_order_that_is_not_understood_or_not_current_is_refused(
    child: Child, program: Path, changes: dict[str, object]
) -> None:
    child.ask(_opening(program))
    result = child.ask(_signed(_order(program) | changes))
    assert result is not None
    assert (result["outcome"], result["reason"]) == ("not_created", "order_refused")
    assert _never_ran(program)


def test_other_protocol_version_is_answered_and_then_left(child: Child, program: Path) -> None:
    ready = child.ask(_opening(program, protocol="phoenix.governed-executor.v3"))
    assert ready is not None and ready["protocol"] == PROTOCOL
    assert child.answer() is None
    assert child.end() == 2


def test_entrypoint_uses_only_the_package_beside_it(tmp_path: Path, program: Path) -> None:
    """An editable installation adds the original source to the path of the same interpreter."""

    package = tmp_path / "package"
    shutil.copytree(SOURCE / "theos" / "governed", package / "theos" / "governed")
    (package / "theos" / "__init__.py").touch()
    shutil.copy(SOURCE / "governed_executor.py", package)
    protocol = package / "theos" / "governed" / "protocol.py"
    text = protocol.read_text(encoding="utf-8")
    assert text.count(f'PROTOCOL = "{PROTOCOL}"') == 1
    protocol.write_text(text.replace("executor.v1", "executor.copy", 1), encoding="utf-8")
    child = Child(tmp_path / "local", package)
    ready = child.ask(_opening(program))
    assert ready is not None and ready["protocol"] == "phoenix.governed-executor.copy"
    child.end()


def test_entrypoint_loads_only_what_an_order_needs() -> None:
    code = (
        "import json, sys; before = set(sys.modules); sys.path.insert(0, sys.argv[1]); "
        "import theos.governed.executor; print(json.dumps(sorted(set(sys.modules) - before)))"
    )
    output = subprocess.run(
        [sys.executable, "-I", "-B", "-S", "-c", code, str(SOURCE)],
        check=True,
        capture_output=True,
        text=True,
    ).stdout
    loaded = set(json.loads(output))
    assert {name for name in loaded if name.startswith("theos")} == {
        "theos",
        "theos.governed",
        "theos.governed.close",
        "theos.governed.executor",
        "theos.governed.launch",
        "theos.governed.mode",
        "theos.governed.protocol",
    }
    # With -S no installed package exists, so all the rest is the standard library.
    assert not loaded & {"subprocess", "socket", "shutil", "sqlite3", "asyncio"}


def test_unknown_settings_folder_ends_the_executor_before_any_answer(
    tmp_path: Path, program: Path
) -> None:
    child = Child(tmp_path / "local", LOCALAPPDATA="")
    child.send(_opening(program))
    assert child.answer() is None
    assert child.end() == 2


# Messages that end the session


def _run(*messages: object) -> tuple[list[dict[str, object]], bool]:
    """Run one session in memory. Return its answers and whether it left normally."""

    target = io.BytesIO()
    try:
        executor.run(io.BytesIO(b"".join(map(_frame, messages))), target)
        normal = True
    except SessionEndedError:
        normal = False
    target.seek(0)
    answers = []
    while (data := read_message(target)) is not None:
        answers.append(json.loads(data)["message"])
    return answers, normal


@pytest.fixture
def launches(monkeypatch, governed: Path) -> list[str]:
    noted: list[str] = []

    def note(executable: str, *_arguments: object, **_options: object) -> launch.CreatedProcess:
        noted.append(executable)
        return launch.CreatedProcess(1, 1)

    monkeypatch.setattr(executor, "launch_program", note)
    return noted


def test_session_in_memory_reaches_the_launch(program: Path, launches: list[str]) -> None:
    answers, normal = _run(_opening(program), _signed(_order(program)))
    assert normal and [answer["type"] for answer in answers] == ["ready", "result"]
    assert launches == [str(program)]


@pytest.mark.parametrize(
    "change",
    [
        {"type": "ready"},
        {"protocol": 1},
        {"session": "x"},
        {"session": 1},
        {"key": "00"},
        {"key": KEY.hex() + "\n"},
        {"key": KEY.hex().upper()},
        {"extra": 1},
        {"catalogue": []},
        {"catalogue": {}},
        {"catalogue": ["probe"]},
    ],
)
def test_opening_that_is_not_exact_ends_the_session(
    program: Path, launches: list[str], change: dict[str, object]
) -> None:
    assert _run(_opening(program, **change), _signed(_order(program))) == ([], False)
    assert launches == []


@pytest.mark.parametrize(
    "change",
    [
        {"application": "Probe"},
        {"application": "../probe"},
        {"application": 1},
        {"executable": "probe.exe"},
        {"executable": r"\\server\share\probe.exe"},
        {"executable": r"\\?\C:\probe.exe"},
        {"executable": r"C:probe.exe"},
        {"executable": "C:/probe.exe"},
        {"executable": r"C:\probe.exe:stream.exe"},
        {"executable": r"C:\probe.cmd"},
        {"executable": 'C:\\a" --option "b.exe'},
        {"executable": "C:\\probe\0.exe"},
        {"working_directory": "folder"},
        {"working_directory": None},
        {"arguments": "--anything"},
    ],
)
def test_catalogue_holds_only_exact_local_programs(
    program: Path, launches: list[str], change: dict[str, object]
) -> None:
    opening = _opening(program)
    opening["catalogue"][0] |= change  # type: ignore[index]
    assert _run(opening, _signed(_order(program))) == ([], False)
    assert launches == []


def test_catalogue_is_bounded_and_names_each_program_once(
    program: Path, launches: list[str]
) -> None:
    entry = _opening(program)["catalogue"][0]  # type: ignore[index]
    many = [entry | {"application": f"p{number}"} for number in range(17)]
    assert _run(_opening(program, catalogue=many)) == ([], False)
    assert _run(_opening(program, catalogue=[entry, entry])) == ([], False)
    assert len(_run(_opening(program, catalogue=many[:16]))[0]) == 1


def _altered(program: Path, change: str) -> object:
    order = _order(program)
    signed = _signed(order)
    match change:
        case "altered":
            return signed | {"message": order | {"sha256": "0" * 64}}
        case "other key":
            return _signed(order, b"x" * 32)
        case "unsigned":
            return order
        case "signature type":
            return signed | {"signature": 1}
        case "signature text":
            return signed | {"signature": "é" * 64}
        case "more in the envelope":
            return signed | {"note": 1}
        case "other session":
            return _signed(order | {"session": SESSION.replace("1", "2")})
        case "more fields":
            return _signed(order | {"arguments": "--anything"})
        case "missing field":
            del order["expires_at_ms"]
            return _signed(order)
        case "other type":
            return _signed(order | {"type": "launch"})
        case "number as truth":
            return _signed(order | {"number": True})
        case "number as text":
            return _signed(order | {"number": "1"})
        case "expiry as text":
            return _signed(order | {"expires_at_ms": "1"})
        case "digest":
            return _signed(order | {"sha256": "0"})
        case "application list":
            return _signed(order | {"application": ["probe"]})
        case "action list":
            return _signed(order | {"action": ["launch"]})
        case "close with more":
            return _signed({"type": "close", "session": SESSION, "note": 1})
        case "duplicate":
            return _canonical(signed).replace(b'"type":', b'"type":"x","type":', 1)
        case "fraction":
            return _canonical(signed).replace(b'"number":1', b'"number":1.0', 1)
        case "not a number":
            return _canonical(signed).replace(b'"number":1', b'"number":NaN', 1)
        case "not json":
            return b"launch"
        case "not text":
            return b"\xff\xfe"
        case "deep":
            return b"[" * 200_000
        case "list":
            return [signed]
        case "empty":
            return b""
    raise AssertionError(change)


@pytest.mark.parametrize(
    "change",
    [
        "altered", "other key", "unsigned", "signature type", "signature text",
        "more in the envelope", "other session", "more fields", "missing field", "other type",
        "number as truth", "number as text", "expiry as text", "digest", "application list",
        "action list", "close with more", "duplicate", "fraction", "not a number", "not json",
        "not text", "deep", "list", "empty",
    ],
)  # fmt: skip
def test_message_that_is_not_exact_ends_the_session_without_an_effect(
    program: Path, launches: list[str], change: str
) -> None:
    answers, normal = _run(_opening(program), _altered(program, change), _signed(_order(program)))
    assert not normal
    assert [answer["type"] for answer in answers] == ["ready"]
    assert launches == []


def test_nothing_is_done_after_close(program: Path, launches: list[str]) -> None:
    closing = _signed({"type": "close", "session": SESSION})
    answers, normal = _run(_opening(program), closing, _signed(_order(program)))
    assert normal and len(answers) == 1 and launches == []


@pytest.mark.parametrize(
    "data",
    [b"\0\0", b"\0\0\0\x05ab", b"\0\x04\0\x01" + b"x" * 262_145],
    ids=["size", "content", "too large"],
)
def test_message_that_is_cut_or_too_large_ends_the_session(data: bytes) -> None:
    with pytest.raises(SessionEndedError):
        read_message(io.BytesIO(data))


@pytest.mark.parametrize(
    ("error", "outcome", "reason"),
    [
        (LaunchRefusedError(Refusal.START_FAILED), "not_created", "start_failed"),
        (LaunchRefusedError(Refusal.ELEVATED), "not_created", "elevated"),
        (LaunchUnknownError(), "unknown", None),
    ],
)
def test_answer_says_only_what_is_known(
    monkeypatch, governed: Path, program: Path, error: Exception, outcome: str, reason: str | None
) -> None:
    def fail(*_arguments: object, **_options: object) -> None:
        raise error

    monkeypatch.setattr(executor, "launch_program", fail)
    answer = _run(_opening(program), _signed(_order(program)))[0][1]
    assert (answer["outcome"], answer["reason"], answer["process"]) == (outcome, reason, None)


# The launch by itself


def _launch(program: Path, folder: Path | None = None, **options: object):
    digest = hashlib.sha256(program.read_bytes()).hexdigest() if program.is_file() else "0" * 64
    return launch_program(
        str(program),
        str(folder or program.parent),
        digest,
        **({"still_ordered": lambda: True} | options),  # type: ignore[arg-type]
    )


def _refusal(*arguments: Path, **options: object) -> Refusal:
    with pytest.raises(LaunchRefusedError) as caught:
        _launch(*arguments, **options)
    return caught.value.reason


def test_file_and_folder_are_held_until_the_process_exists(program: Path) -> None:
    attempts: list[str] = []

    def attempt(what: str, work) -> None:
        try:
            work()
        except OSError:
            attempts.append(what)

    def somebody_tries() -> bool:
        attempt("write", lambda: program.open("ab").close())
        attempt("delete", program.unlink)
        attempt("rename", lambda: program.rename(program.with_name("other.exe")))
        attempt("move", lambda: program.parent.rename(program.parent.with_name("other")))
        return True

    _launch(program, still_ordered=somebody_tries)
    assert attempts == ["write", "delete", "rename", "move"]
    _wait_for(program.parent / "left.txt")


def test_order_that_ran_out_during_the_check_creates_nothing(program: Path) -> None:
    assert _refusal(program, still_ordered=lambda: False) is Refusal.ORDER_REFUSED
    assert _never_ran(program)


def test_program_that_is_missing_or_is_a_folder_is_refused(program: Path) -> None:
    assert _refusal(program.with_name("none.exe")) is Refusal.FILE_UNAVAILABLE
    folder = program.with_name("folder.exe")
    folder.mkdir()
    assert _refusal(folder) is Refusal.FILE_UNAVAILABLE


def test_program_that_somebody_is_writing_is_refused(program: Path) -> None:
    with program.open("ab"):
        assert _refusal(program) is Refusal.FILE_UNAVAILABLE


def test_path_through_a_link_or_another_name_is_refused(tmp_path: Path, program: Path) -> None:
    junction = tmp_path / "junction"
    subprocess.run(
        ["cmd", "/c", "mklink", "/J", str(junction), str(program.parent)],
        check=True,
        capture_output=True,
    )
    try:
        assert _refusal(junction / program.name) is Refusal.FILE_UNAVAILABLE
        assert _refusal(program, junction) is Refusal.FILE_UNAVAILABLE
    finally:
        junction.rmdir()
    steps = program.parent / ".." / program.parent.name / program.name
    assert _refusal(steps) is Refusal.FILE_UNAVAILABLE
    assert _never_ran(program)


def test_letter_case_of_the_path_does_not_matter(program: Path) -> None:
    assert _launch(program.with_name("PROBE.EXE")).number > 0
    _wait_for(program.parent / "left.txt")


def test_missing_working_directory_is_refused(program: Path) -> None:
    assert _refusal(program, program.parent / "none") is Refusal.FILE_UNAVAILABLE
    assert _refusal(program, program) is Refusal.FILE_UNAVAILABLE
    assert _never_ran(program)


def test_file_that_windows_cannot_run_is_refused(program: Path) -> None:
    program.write_bytes(b"@echo off\r\n")
    assert _refusal(program) is Refusal.START_FAILED


def test_program_that_needs_elevation_is_not_opened(built_probe: Path, tmp_path: Path) -> None:
    folder = tmp_path.resolve()
    (folder / "probe.cs").write_text(PROBE, encoding="utf-8")
    (folder / "probe.manifest").write_text(
        '<assembly xmlns="urn:schemas-microsoft-com:asm.v1" manifestVersion="1.0">'
        '<trustInfo xmlns="urn:schemas-microsoft-com:asm.v3"><security><requestedPrivileges>'
        '<requestedExecutionLevel level="requireAdministrator" uiAccess="false"/>'
        "</requestedPrivileges></security></trustInfo></assembly>",
        encoding="utf-8",
    )
    subprocess.run(
        [str(CSC), "/nologo", "/target:winexe", "/win32manifest:probe.manifest", "probe.cs"],
        cwd=folder,
        check=True,
        capture_output=True,
    )
    assert _refusal(folder / "probe.exe") is Refusal.START_FAILED
    assert not (folder / "report.txt").exists()


@pytest.mark.parametrize("elevated", [True, None])
def test_executor_with_elevation_opens_nothing(
    monkeypatch, program: Path, elevated: bool | None
) -> None:
    monkeypatch.setattr(launch, "_is_elevated", lambda _token: elevated)
    assert _refusal(program) is Refusal.ELEVATED
    assert _never_ran(program)


def test_other_image_in_place_of_the_program_never_runs(monkeypatch, program: Path) -> None:
    monkeypatch.setattr(launch, "_image", lambda _process: r"C:\Windows\System32\other.exe")
    assert _refusal(program) is Refusal.START_FAILED
    assert _never_ran(program)


def test_doubt_about_the_end_of_a_wrong_process_is_not_a_refusal(
    monkeypatch, program: Path
) -> None:
    numbers: list[int] = []

    class Kernel:
        def __getattr__(self, name: str) -> object:
            return getattr(kernel, name)

        def TerminateProcess(self, process: int, _code: int) -> int:
            number = WinDLL("kernel32").GetProcessId(wintypes.HANDLE(process))
            numbers.append(number)
            return 0

    kernel = launch._KERNEL32
    monkeypatch.setattr(launch, "_KERNEL32", Kernel())
    monkeypatch.setattr(launch, "_image", lambda _process: "")
    monkeypatch.setattr(launch, "_END_WAIT_MS", 50)
    try:
        with pytest.raises(LaunchUnknownError):
            _launch(program)
    finally:
        for number in numbers:
            psutil.Process(number).kill()
    assert len(numbers) == 1


def test_real_token_of_this_process_is_read() -> None:
    with launch._own_token() as token:
        elevated = launch._is_elevated(token)
    shell = WinDLL("shell32")
    assert elevated is bool(shell.IsUserAnAdmin())
