"""Governed mode: the setting, the one check, every path to it, and the window."""

from __future__ import annotations

import ast
from pathlib import Path

import pytest
from PySide6.QtCore import QPoint, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QMessageBox

from theos import bootstrap
from theos.core.actions.contracts import ActionRequest, ActionResult, ActionRisk
from theos.core.actions.phoenix_boundary import AuthorizationDenial
from theos.core.actions.registry import ActionRegistry
from theos.core.tools import ToolCall, build_default_tool_catalog
from theos.governed import mode
from theos.governed.mode import GovernedMode, governed_mode, set_governed_mode
from theos.integrations.ai import AIContinuation, AIReply, AIToolTurn
from theos.lyra.execution import SequentialActionExecutor, ToolLoopExecutor
from theos.shell.assistant.main_window import ActionWorker, MainWindow

SOURCE = Path(__file__).resolve().parents[2] / "src"
REFUSED = "PHOENIX_AUTHORITY_NOT_CONNECTED"


# The setting


def test_absent_setting_means_off(governed_mode_setting: Path) -> None:
    assert not governed_mode_setting.exists()
    assert governed_mode() is GovernedMode.OFF
    assert governed_mode().is_on is False


def test_setting_is_written_and_read_back(governed_mode_setting: Path) -> None:
    set_governed_mode(True)
    assert governed_mode() is GovernedMode.ON
    set_governed_mode(False)
    assert governed_mode() is GovernedMode.OFF
    assert [item.name for item in governed_mode_setting.parent.iterdir()] == ["governed-mode.txt"]


@pytest.mark.parametrize(
    "content",
    [b"", b"OFF", b"off off", b"of", b"false", b"0", b"\xff\xfeo\x00f\x00f\x00", b"off" + b" " * 40],
)
def test_setting_that_is_not_understood_means_on(
    governed_mode_setting: Path, content: bytes
) -> None:
    governed_mode_setting.write_bytes(content)
    assert governed_mode() is GovernedMode.UNREADABLE
    assert governed_mode().is_on is True


def test_setting_that_cannot_be_opened_means_on(governed_mode_setting: Path) -> None:
    governed_mode_setting.mkdir()
    assert governed_mode() is GovernedMode.UNREADABLE


def test_setting_edited_by_hand_with_a_line_end_is_understood(governed_mode_setting: Path) -> None:
    governed_mode_setting.write_bytes(b"off\r\n")
    assert governed_mode() is GovernedMode.OFF
    governed_mode_setting.write_bytes(b"on\r\n")
    assert governed_mode() is GovernedMode.ON


def test_failed_write_keeps_the_setting_and_leaves_nothing_behind(
    governed_mode_setting: Path, monkeypatch
) -> None:
    set_governed_mode(True)

    def refuse(*_arguments: object) -> None:
        raise PermissionError

    monkeypatch.setattr(mode.os, "replace", refuse)
    with pytest.raises(PermissionError):
        set_governed_mode(False)
    assert governed_mode() is GovernedMode.ON
    assert [item.name for item in governed_mode_setting.parent.iterdir()] == ["governed-mode.txt"]


@pytest.mark.parametrize("folder", [None, "", "relative"])
def test_unknown_settings_folder_means_on(monkeypatch, folder: str | None) -> None:
    monkeypatch.undo()  # Back to the real function, and only to compute a path that is refused.
    if folder is None:
        monkeypatch.delenv("LOCALAPPDATA")
    else:
        monkeypatch.setenv("LOCALAPPDATA", folder)
    assert governed_mode() is GovernedMode.UNREADABLE


def test_setting_has_one_place_for_each_windows_user(monkeypatch, tmp_path: Path) -> None:
    monkeypatch.undo()
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path))
    assert mode.governed_mode_path() == tmp_path / "TheOS" / "settings" / "governed-mode.txt"


# Every registered action, through every path


def _spied_registry(monkeypatch) -> tuple[ActionRegistry, list[str]]:
    """The real registrations. Nothing real can run, and every attempt is noted."""

    calls: list[str] = []

    def spy(self, name, handler, *, risk=ActionRisk.NORMAL, confirmation_preview=None):
        def note(what: str, answer: object):
            def called(request: ActionRequest) -> object:
                calls.append(f"{what} {name}")
                if what == "handler":
                    return ActionResult(request_id=request.request_id, success=True, message="ok")
                return answer

            return called

        original(self, name, note("handler", None), risk=note("risk", ActionRisk.NORMAL))

    original = ActionRegistry.register
    monkeypatch.setattr(ActionRegistry, "register", spy)
    registry = bootstrap.build_action_registry()
    assert len(registry.names()) == 62
    return registry, calls


class _Catalog:
    """Accept every name, so that the tool loop reaches the registry with each action."""

    def build_action_request(self, call: ToolCall) -> ActionRequest:
        return ActionRequest(action=call.name, arguments=dict(call.arguments))


class _Provider:
    def __init__(self, name: str) -> None:
        self._turn = AIToolTurn(
            calls=(ToolCall(name=name, arguments={}, call_id="call-1"),),
            continuation=AIContinuation(provider_id="fake", state=()),
            provider_id="fake",
        )

    def respond(self, text, *, history=(), tools=()):
        return self._turn

    def continue_after_tools(self, turn, results):
        return AIReply(text="done", provider_id="fake")


def _through_window(registry: ActionRegistry, name: str) -> ActionResult:
    results: list[ActionResult] = []
    worker = ActionWorker(registry, ActionRequest(action=name))
    worker.signals.finished.connect(results.append, Qt.ConnectionType.DirectConnection)
    worker.run()
    return results[0]


def _through_sequence(registry: ActionRegistry, name: str) -> ActionResult:
    return SequentialActionExecutor(registry).execute((ActionRequest(action=name),)).results[0]


def _through_tool_loop(registry: ActionRegistry, name: str) -> ActionResult:
    results: list[ActionResult] = []
    execute = registry.execute

    def noted(request: ActionRequest) -> ActionResult:
        results.append(execute(request))
        return results[-1]

    registry.execute = noted  # type: ignore[method-assign]
    try:
        loop = ToolLoopExecutor(_Provider(name), registry, _Catalog())  # type: ignore[arg-type]
        outcome = loop.execute("abra o bloco de notas")
        if outcome.pending_confirmation is not None:
            # The hardest case for the check: somebody already said yes.
            loop.resume(outcome.pending_confirmation, approved=True)
    finally:
        del registry.execute  # type: ignore[method-assign]
    return results[0]


PATHS = [_through_window, _through_sequence, _through_tool_loop]


@pytest.mark.parametrize("path", PATHS)
def test_every_action_is_refused_through_every_path(monkeypatch, path) -> None:
    registry, calls = _spied_registry(monkeypatch)
    set_governed_mode(True)
    for name in registry.names():
        result = path(registry, name)
        assert result.success is False, name
        assert result.error_code == REFUSED, name
        assert result.effect_dispatched is False, name
        assert "Phoenix" in result.message
    assert calls == []


@pytest.mark.parametrize("path", PATHS)
def test_every_action_still_runs_while_the_mode_is_off(monkeypatch, path) -> None:
    registry, calls = _spied_registry(monkeypatch)
    for name in registry.names():
        assert path(registry, name).success is True, name
    assert [call for call in calls if call.startswith("handler ")] == [
        f"handler {name}" for name in registry.names()
    ]


def test_setting_that_cannot_be_read_refuses_too(
    monkeypatch, governed_mode_setting: Path
) -> None:
    registry, calls = _spied_registry(monkeypatch)
    governed_mode_setting.write_bytes(b"?")
    assert registry.execute(ActionRequest(action="write_text_file")).error_code == REFUSED
    assert calls == []


def test_change_is_obeyed_by_a_registry_that_already_exists(monkeypatch) -> None:
    registry, calls = _spied_registry(monkeypatch)
    request = ActionRequest(action="system_status")
    assert registry.execute(request).success is True
    set_governed_mode(True)
    assert registry.execute(request).error_code == REFUSED
    set_governed_mode(False)
    assert registry.execute(request).success is True
    assert calls == ["handler system_status"] * 2


def test_governed_mode_asks_nothing_and_looks_at_nothing(monkeypatch) -> None:
    registry, calls = _spied_registry(monkeypatch)
    set_governed_mode(True)
    for name in registry.names():
        request = ActionRequest(action=name)
        # If the mode is turned off right after this answer, a person is still asked.
        assert registry.risk_for(request) is ActionRisk.PRIVILEGED
        preview = registry.confirmation_preview_for(request)
        assert preview is not None and preview.allowed is False
        assert "Phoenix" in preview.text
    assert calls == []


def test_refusal_code_is_the_one_of_the_unconnected_boundary() -> None:
    assert mode.GOVERNED_REFUSAL_CODE == AuthorizationDenial.AUTHORITY_NOT_CONNECTED.value


# No other door. These lists are closed on purpose: a new entry needs a review.

_EFFECT_MODULES = {
    "_winapi", "asyncio.subprocess", "comtypes", "ctypes", "multiprocessing", "psutil",
    "pythoncom", "pywintypes", "send2trash", "shutil", "socket", "sqlite3", "subprocess",
    "tempfile", "webbrowser", "winreg", "winsound",
}  # fmt: skip
_EFFECT_CALLS = {
    "execl", "execv", "kill", "link", "makedirs", "mkdir", "popen", "posix_spawn", "remove",
    "rename", "replace", "rmdir", "spawnl", "spawnv", "startfile", "symlink", "system", "unlink",
}  # fmt: skip
_ADAPTERS = {f"integrations/windows/{name}.py" for name in (
    "applications", "desktop_windows", "file_system", "git_local", "processes", "python_tests",
    "system_status",
)}  # fmt: skip
_MAY_CAUSE_EFFECTS = _ADAPTERS | {
    "core/actions/processes.py",  # Reads names of exceptions from psutil.
    "core/applications/registry.py",  # Searches PATH, only for the launch action.
    "governed/close.py",  # The close request ordered by Phoenix. It writes nothing.
    "governed/launch.py",  # The launch ordered by Phoenix.
    "governed/mode.py",  # Writes the setting.
    "integrations/b4b_s3b5_fixture_supervisor.py",  # Isolated proof, outside the runtime.
    "integrations/b4b_s3b8_disposable_ipc_supervisor.py",  # Isolated proof, outside the runtime.
    "lyra/memory/sqlite_store.py",  # The memory of LYRA, in its own database.
}


def _tree(path: Path) -> ast.Module:
    return ast.parse(path.read_text(encoding="utf-8"))


def _modules() -> dict[str, ast.Module]:
    root = SOURCE / "theos"
    return {path.relative_to(root).as_posix(): _tree(path) for path in root.rglob("*.py")}


def _imports(tree: ast.Module) -> set[str]:
    found: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            found.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            found.add(node.module)
            found.update(f"{node.module}.{alias.name}" for alias in node.names)
    return found


def _can_cause_effects(tree: ast.Module) -> bool:
    names = _imports(tree)
    return (
        any(
            name in _EFFECT_MODULES
            or name.split(".")[0] in _EFFECT_MODULES
            or name.startswith("win32")
            or (name.startswith("os.") and name.removeprefix("os.") in _EFFECT_CALLS)
            for name in names
        )
        or any(
            isinstance(node, ast.Attribute)
            and isinstance(node.value, ast.Name)
            and node.value.id == "os"
            and node.attr in _EFFECT_CALLS
            for node in ast.walk(tree)
        )
        or any(
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Name)
            and node.func.id in {"__import__", "eval", "exec", "open"}
            for node in ast.walk(tree)
        )
    )


def test_effects_come_only_from_reviewed_modules() -> None:
    found = {name for name, tree in _modules().items() if _can_cause_effects(tree)}
    assert found - _MAY_CAUSE_EFFECTS == set()
    assert "core/actions/registry.py" not in found


def test_only_the_actions_use_the_windows_adapters() -> None:
    users = {
        name
        for name, tree in _modules().items()
        if any(item.startswith("theos.integrations.windows") for item in _imports(tree))
    }
    assert users == {"bootstrap.py"} | {
        f"core/actions/{name}.py"
        for name in (
            "desktop_windows", "file_system", "git_local", "open_application", "processes",
            "python_tests", "system_status",
        )
    }  # fmt: skip


def test_only_the_registry_reaches_a_handler() -> None:
    modules = _modules()
    users = {
        name
        for name, tree in modules.items()
        if any(item.startswith("theos.core.actions.") and item.split(".")[3] in {
            "desktop_windows", "file_system", "git_local", "open_application", "processes",
            "python_tests", "system_status",
        } for item in _imports(tree))
    }  # fmt: skip
    # The bootstrap hands every action to the registry and keeps none. The Git actions only share
    # one function that classifies a path.
    assert users == {"bootstrap.py", "core/actions/git_local.py"}
    assert {
        item for item in _imports(modules["core/actions/git_local.py"])
        if item.startswith("theos.core.actions.file_system.")
    } == {"theos.core.actions.file_system._is_privileged_read_path"}
    direct = [
        node
        for node in ast.walk(modules["bootstrap.py"])
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "execute"
    ]
    assert direct == []

    handler_calls = [
        node
        for node in ast.walk(modules["core/actions/registry.py"])
        if isinstance(node, ast.Call)
        and isinstance(node.func, ast.Attribute)
        and node.func.attr == "handler"
    ]
    assert len(handler_calls) == 1


def test_only_the_window_can_change_the_mode() -> None:
    writers = {
        name for name, tree in _modules().items()
        if "theos.governed.mode.set_governed_mode" in _imports(tree)
        or "theos.governed.mode" in {
            alias.name for node in ast.walk(tree) if isinstance(node, ast.Import)
            for alias in node.names
        }
    }  # fmt: skip
    assert writers == {"shell/assistant/main_window.py"}
    names = {definition.name for definition in build_default_tool_catalog().definitions()}
    assert not any("govern" in name or "phoenix" in name for name in names)


# The window


class _NoProvider:
    provider_id = "fake"

    def respond(self, text, *, history=(), tools=()):
        raise AssertionError("no model in this test")


class _Pool:
    def __init__(self) -> None:
        self.workers: list[object] = []

    def start(self, worker: object) -> None:
        self.workers.append(worker)


@pytest.fixture
def window(monkeypatch):
    application = QApplication.instance() or QApplication([])
    registry, calls = _spied_registry(monkeypatch)
    window = MainWindow(
        registry,
        object(),  # type: ignore[arg-type]
        _NoProvider(),  # type: ignore[arg-type]
        build_default_tool_catalog(),
    )
    window._pool = _Pool()  # type: ignore[assignment]
    window.show()
    application.processEvents()
    try:
        yield window, calls
    finally:
        window.close()
        window.deleteLater()
        application.processEvents()


def _click(window: MainWindow) -> None:
    QTest.mouseClick(
        window.governed_mode_toggle,
        Qt.MouseButton.LeftButton,
        pos=QPoint(8, 8),
    )


def test_window_starts_with_the_mode_off_and_a_person_turns_it_on(window) -> None:
    host, _ = window
    assert host.governed_mode_status.text() == "Modo governado: desligado"
    assert host.governed_mode_toggle.isChecked() is False
    _click(host)
    assert governed_mode() is GovernedMode.ON
    assert host.governed_mode_status.text().startswith("Modo governado: LIGADO")
    assert host.governed_mode_toggle.isChecked() is True
    _click(host)
    assert governed_mode() is GovernedMode.OFF
    assert host.governed_mode_status.text() == "Modo governado: desligado"


def test_window_shows_a_change_made_elsewhere_without_writing_it(
    window, governed_mode_setting: Path
) -> None:
    host, _ = window
    governed_mode_setting.write_bytes(b"on")
    host._governed_mode_timer.timeout.emit()
    assert host.governed_mode_toggle.isChecked() is True
    governed_mode_setting.unlink()
    host._governed_mode_timer.timeout.emit()
    assert host.governed_mode_toggle.isChecked() is False
    assert not governed_mode_setting.exists()
    assert host._governed_mode_timer.isActive()


def test_window_says_that_the_setting_cannot_be_read_and_can_repair_it(
    window, governed_mode_setting: Path
) -> None:
    host, _ = window
    governed_mode_setting.write_bytes(b"?")
    host._refresh_governed_mode()
    assert host.governed_mode_toggle.isChecked() is True
    assert "não consegui ler" in host.governed_mode_status.text()
    _click(host)
    assert governed_mode() is GovernedMode.OFF


def test_window_does_not_claim_a_change_that_was_not_written(window, monkeypatch) -> None:
    host, _ = window

    def refuse(*_arguments: object) -> None:
        raise PermissionError

    monkeypatch.setattr(mode.os, "replace", refuse)
    _click(host)
    assert host.governed_mode_toggle.isChecked() is False
    assert host.governed_mode_status.text() == "Modo governado: desligado"
    assert "Não consegui gravar o modo governado" in host.chat.toPlainText()


def test_typing_in_a_window_that_just_opened_does_not_change_the_mode(window) -> None:
    host, _ = window
    assert host.focusWidget() is not host.governed_mode_toggle


def test_mode_can_be_changed_while_a_task_is_running(window) -> None:
    host, _ = window
    host._set_busy(True)
    _click(host)
    assert governed_mode() is GovernedMode.ON


def test_window_says_why_and_never_asks_for_a_confirmation(window, monkeypatch) -> None:
    host, calls = window

    def asked(*_arguments: object, **_options: object) -> None:
        raise AssertionError("nobody may be asked to confirm a refused action")

    monkeypatch.setattr(QMessageBox, "question", asked)
    set_governed_mode(True)
    host._handle_direct_action(
        ActionRequest(action="open_application", arguments={"application": "cmd"})
    )
    assert "Modo governado ligado" in host.chat.toPlainText()
    assert host._pool.workers == []
    assert calls == []


def test_window_says_why_when_the_mode_changes_before_the_execution(window) -> None:
    host, calls = window
    host._handle_direct_action(
        ActionRequest(action="open_application", arguments={"application": "notepad"})
    )
    set_governed_mode(True)
    worker = host._pool.workers[0]
    worker.run()
    QApplication.processEvents()
    assert "Modo governado ligado" in host.chat.toPlainText()
    assert calls == ["risk open_application"]
