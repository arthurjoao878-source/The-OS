from __future__ import annotations

import pytest
from PySide6.QtCore import Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from theos.core.actions.registry import ActionRegistry
from theos.core.tools import build_default_tool_catalog
from theos.integrations.ai import AIReply
from theos.shell.assistant.main_window import MainWindow


class NoCallProvider:
    provider_id = "controlled"

    def __init__(self):
        self.calls = 0

    def respond(self, text, *, history=(), tools=()):
        self.calls += 1
        return AIReply(text="unexpected", provider_id="controlled")

    def continue_after_tools(self, turn, results):
        raise AssertionError("provider continuation forbidden")

    def reply(self, text, *, history=()):
        raise AssertionError("provider reply forbidden")


class NoRunPool:
    def __init__(self):
        self.workers = []

    def start(self, worker):
        self.workers.append(worker)


@pytest.fixture
def host():
    app = QApplication.instance() or QApplication([])
    _ = app
    provider = NoCallProvider()
    memory = object()
    window = MainWindow(
        ActionRegistry(), memory, provider, build_default_tool_catalog()
    )
    pool = NoRunPool()
    window._pool = pool
    try:
        yield window, provider, memory, pool
    finally:
        window.close()


def prepare(window, query="alfa"):
    window.show()
    QApplication.processEvents()
    window.task_timeline_view.setPlainText("Alfa alfa ALFA\nalfa")
    window.task_timeline_find_query.setText(query)
    QApplication.processEvents()


def snapshot(window):
    return (
        window._task_timeline.snapshot(),
        window._task_timeline.summary(),
        window.task_timeline_interruptions_only.isChecked(),
        window.task_timeline_interruption_category.currentIndex(),
        window.input.text(),
        window.transcript_find.text(),
        window.chat.toPlainText(),
        window.task_timeline_view.toPlainText(),
    )


def passive(window, provider, memory, pool, before):
    assert snapshot(window) == before
    assert window._memory is memory
    assert window.task_timeline_view.isReadOnly()
    assert provider.calls == 0
    assert not pool.workers


def labels(window):
    return (
        window.task_timeline_find_count.text(),
        window.task_timeline_find_feedback.text(),
        window.task_timeline_find_position.text(),
    )


def selected(window):
    return window.task_timeline_view.textCursor().selectedText()


def test_default_disabled_and_accessible(host):
    window, provider, memory, pool = host
    toggle = window.task_timeline_find_case_sensitive
    assert toggle.objectName() == "lyra_task_timeline_find_case_sensitive"
    assert toggle.accessibleName() == "Diferenciar maiúsculas e minúsculas na busca da timeline"
    assert not toggle.isChecked()
    passive(window, provider, memory, pool, snapshot(window))


def test_default_case_insensitive_count(host):
    window, provider, memory, pool = host
    prepare(window)
    before = snapshot(window)
    assert labels(window) == ("Ocorrências: 4", "Busca: com ocorrências", "Atual: 0")
    passive(window, provider, memory, pool, before)


def test_toggle_exact_case_count(host):
    window, provider, memory, pool = host
    prepare(window)
    before = snapshot(window)
    window.task_timeline_find_case_sensitive.setChecked(True)
    assert labels(window) == ("Ocorrências: 2", "Busca: com ocorrências", "Atual: 0")
    passive(window, provider, memory, pool, before)


def test_toggle_restores_case_insensitive_count(host):
    window, provider, memory, pool = host
    prepare(window)
    before = snapshot(window)
    window.task_timeline_find_case_sensitive.setChecked(True)
    window.task_timeline_find_case_sensitive.setChecked(False)
    assert labels(window) == ("Ocorrências: 4", "Busca: com ocorrências", "Atual: 0")
    passive(window, provider, memory, pool, before)


def test_uppercase_exact_case_count(host):
    window, provider, memory, pool = host
    prepare(window, "ALFA")
    before = snapshot(window)
    window.task_timeline_find_case_sensitive.setChecked(True)
    assert labels(window) == ("Ocorrências: 1", "Busca: com ocorrências", "Atual: 0")
    passive(window, provider, memory, pool, before)


def test_mixed_case_unmatched_status(host):
    window, provider, memory, pool = host
    prepare(window, "aLfA")
    before = snapshot(window)
    assert labels(window)[0] == "Ocorrências: 4"
    window.task_timeline_find_case_sensitive.setChecked(True)
    assert labels(window) == ("Ocorrências: 0", "Busca: sem ocorrências", "Atual: 0")
    passive(window, provider, memory, pool, before)


def test_empty_query_remains_inactive(host):
    window, provider, memory, pool = host
    prepare(window, "")
    before = snapshot(window)
    window.task_timeline_find_case_sensitive.setChecked(True)
    assert labels(window) == ("Ocorrências: 0", "Busca: inativa", "Atual: 0")
    passive(window, provider, memory, pool, before)


def test_next_exact_case_first_selection(host):
    window, provider, memory, pool = host
    prepare(window)
    before = snapshot(window)
    window.task_timeline_find_case_sensitive.setChecked(True)
    window.task_timeline_find_next.click()
    assert selected(window) == "alfa"
    assert labels(window)[2] == "Atual: 1"
    passive(window, provider, memory, pool, before)


def test_next_exact_case_second_selection(host):
    window, provider, memory, pool = host
    prepare(window)
    before = snapshot(window)
    window.task_timeline_find_case_sensitive.setChecked(True)
    window.task_timeline_find_next.click()
    window.task_timeline_find_next.click()
    assert selected(window) == "alfa"
    assert labels(window)[2] == "Atual: 2"
    passive(window, provider, memory, pool, before)


def test_next_exact_case_wrap(host):
    window, provider, memory, pool = host
    prepare(window)
    before = snapshot(window)
    window.task_timeline_find_case_sensitive.setChecked(True)
    for _ in range(3):
        window.task_timeline_find_next.click()
    assert labels(window)[2] == "Atual: 1"
    passive(window, provider, memory, pool, before)


def test_previous_exact_case_last(host):
    window, provider, memory, pool = host
    prepare(window)
    before = snapshot(window)
    window.task_timeline_find_case_sensitive.setChecked(True)
    window.task_timeline_find_previous.click()
    assert selected(window) == "alfa"
    assert labels(window)[2] == "Atual: 2"
    passive(window, provider, memory, pool, before)


def test_previous_exact_case_wrap(host):
    window, provider, memory, pool = host
    prepare(window)
    before = snapshot(window)
    window.task_timeline_find_case_sensitive.setChecked(True)
    for _ in range(3):
        window.task_timeline_find_previous.click()
    assert labels(window)[2] == "Atual: 2"
    passive(window, provider, memory, pool, before)


def test_change_case_resets_invalid_selected_ordinal(host):
    window, provider, memory, pool = host
    prepare(window, "alfa")
    before = snapshot(window)
    window.task_timeline_find_next.click()
    assert selected(window) == "Alfa"
    assert labels(window)[2] == "Atual: 1"
    window.task_timeline_find_case_sensitive.setChecked(True)
    assert labels(window)[2] == "Atual: 0"
    passive(window, provider, memory, pool, before)


def test_change_case_preserves_selected_match(host):
    window, provider, memory, pool = host
    prepare(window, "alfa")
    before = snapshot(window)
    window.task_timeline_find_next.click()
    window.task_timeline_find_next.click()
    assert selected(window) == "alfa"
    window.task_timeline_find_case_sensitive.setChecked(True)
    assert selected(window) == "alfa"
    assert labels(window)[2] == "Atual: 1"
    passive(window, provider, memory, pool, before)


def test_case_sensitive_query_change_recalculates(host):
    window, provider, memory, pool = host
    prepare(window)
    before = snapshot(window)
    window.task_timeline_find_case_sensitive.setChecked(True)
    window.task_timeline_find_query.setText("Alfa")
    assert labels(window) == ("Ocorrências: 1", "Busca: com ocorrências", "Atual: 0")
    passive(window, provider, memory, pool, before)


def test_case_sensitive_document_refresh_recalculates(host):
    window, provider, memory, pool = host
    prepare(window)
    window.task_timeline_find_case_sensitive.setChecked(True)
    before = window._task_timeline.snapshot()
    window.task_timeline_view.setPlainText("ALFA ALFA")
    assert labels(window) == ("Ocorrências: 0", "Busca: sem ocorrências", "Atual: 0")
    assert window._task_timeline.snapshot() == before
    assert provider.calls == 0 and not pool.workers and window._memory is memory


def test_case_sensitive_isolated_between_windows(host):
    window, provider, memory, pool = host
    other_provider = NoCallProvider()
    other_memory = object()
    other = MainWindow(ActionRegistry(), other_memory, other_provider, build_default_tool_catalog())
    try:
        prepare(window)
        prepare(other)
        before = snapshot(window)
        window.task_timeline_find_case_sensitive.setChecked(True)
        assert labels(window)[0] == "Ocorrências: 2"
        assert labels(other)[0] == "Ocorrências: 4"
        assert not other.task_timeline_find_case_sensitive.isChecked()
        passive(window, provider, memory, pool, before)
        assert other_provider.calls == 0
    finally:
        other.close()


def test_case_sensitive_shortcuts_unchanged(host):
    window, provider, memory, pool = host
    prepare(window)
    before = snapshot(window)
    window.task_timeline_find_case_sensitive.setChecked(True)
    window.activateWindow()
    window.task_timeline_find_query.setFocus()
    QApplication.processEvents()
    assert window.task_timeline_find_query.hasFocus()
    QTest.keyClick(window.task_timeline_find_query, Qt.Key.Key_Return, Qt.KeyboardModifier.ShiftModifier)
    QApplication.processEvents()
    assert labels(window)[2] == "Atual: 2"
    QTest.keyClick(window.task_timeline_find_query, Qt.Key.Key_Escape)
    QApplication.processEvents()
    assert labels(window) == ("Ocorrências: 0", "Busca: inativa", "Atual: 0")
    assert window.task_timeline_find_case_sensitive.isChecked()
    passive(window, provider, memory, pool, before)


def test_case_sensitive_query_length_bound(host):
    window, provider, memory, pool = host
    prepare(window, "x" * 120)
    before = snapshot(window)
    window.task_timeline_find_case_sensitive.setChecked(True)
    assert len(window.task_timeline_find_query.text()) == 96
    assert labels(window) == ("Ocorrências: 0", "Busca: sem ocorrências", "Atual: 0")
    passive(window, provider, memory, pool, before)


def test_case_sensitive_no_ai_or_worker_and_draft_preserved(host):
    window, provider, memory, pool = host
    window.input.setText("Rascunho do usuário")
    window.transcript_find.setText("externo")
    prepare(window)
    before = snapshot(window)
    for _ in range(2):
        window.task_timeline_find_case_sensitive.setChecked(True)
        window.task_timeline_find_case_sensitive.setChecked(False)
    passive(window, provider, memory, pool, before)
