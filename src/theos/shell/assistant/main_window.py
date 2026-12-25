from __future__ import annotations

from PySide6.QtCore import QEvent, QObject, QRunnable, Qt, QThreadPool, QTimer, Signal
from PySide6.QtGui import QFont, QKeySequence, QShortcut, QTextCursor, QTextDocument
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMainWindow,
    QMessageBox,
    QPlainTextEdit,
    QPushButton,
    QSlider,
    QVBoxLayout,
    QWidget,
)

from theos.core.actions.contracts import ActionRequest, ActionResult, ActionRisk
from theos.core.actions.policy import requires_confirmation
from theos.core.actions.registry import ActionRegistry
from theos.core.tools import ToolCatalog, ToolDefinition
from theos.governed.mode import GovernedMode, governed_mode, set_governed_mode
from theos.integrations.ai import AIProvider
from theos.lyra.context import ConversationTurn, SessionContext
from theos.lyra.execution import (
    ExecutionControl,
    ExecutionStatus,
    LyraRunState,
    PendingActionConfirmation,
    ToolLoopExecutor,
    ToolLoopResult,
)
from theos.lyra.memory.intent import MemoryIntentKind
from theos.lyra.memory.service import MemoryService
from theos.lyra.perception import PerceptionContext
from theos.lyra.personality import (
    PersonalityContext,
    PersonalityFormality,
    PersonalityTone,
    PersonalityVerbosity,
)
from theos.lyra.planning import LyraPlanner, PlanKind
from theos.shell.assistant.context_status import present_context_status
from theos.shell.assistant.draft_recall import recallable_user_drafts
from theos.shell.assistant.task_timeline import (
    TaskInterruptionKind,
    TaskTimeline,
    present_direct_action_progress,
    present_task_interruption,
)
from theos.shell.assistant.workflow_progress import (
    HostWorkflowProgressView,
    present_run_state,
)

_GOVERNED_MODE_LABELS = {
    GovernedMode.OFF: "Modo governado: desligado",
    GovernedMode.ON: "Modo governado: LIGADO · The Hands só age por ordem do Phoenix",
    GovernedMode.UNREADABLE: (
        "Modo governado: LIGADO · não consegui ler o ajuste, então nada é executado"
    ),
}
_GOVERNED_MODE_REFRESH_MS = 2_000


class WorkerSignals(QObject):
    finished = Signal(object)
    failed = Signal(str)
    progress = Signal(str)
    state = Signal(object)


class ActionWorker(QRunnable):
    def __init__(self, action_registry: ActionRegistry, request: ActionRequest) -> None:
        super().__init__()
        self.action_registry = action_registry
        self.request = request
        self.signals = WorkerSignals()

    def run(self) -> None:
        result = self.action_registry.execute(self.request)
        self.signals.finished.emit(result)


class ToolLoopWorker(QRunnable):
    def __init__(
        self,
        executor: ToolLoopExecutor,
        text: str,
        history: tuple[ConversationTurn, ...],
        tools: tuple[ToolDefinition, ...],
        control: ExecutionControl,
    ) -> None:
        super().__init__()
        self.executor = executor
        self.text = text
        self.history = history
        self.tools = tools
        self.control = control
        self.signals = WorkerSignals()

    def run(self) -> None:
        try:
            result = self.executor.execute(
                self.text,
                history=self.history,
                tools=self.tools,
                control=self.control,
                progress=self.signals.progress.emit,
                state=self.signals.state.emit,
            )
        except (TypeError, ValueError):
            self.signals.failed.emit("O loop de ferramentas retornou um estado inválido.")
            return
        self.signals.finished.emit(result)


class ToolLoopResumeWorker(QRunnable):
    def __init__(
        self,
        executor: ToolLoopExecutor,
        pending: PendingActionConfirmation,
        control: ExecutionControl,
        *,
        approved: bool,
    ) -> None:
        super().__init__()
        self.executor = executor
        self.pending = pending
        self.control = control
        self.approved = approved
        self.signals = WorkerSignals()

    def run(self) -> None:
        try:
            result = self.executor.resume(
                self.pending,
                approved=self.approved,
                control=self.control,
                progress=self.signals.progress.emit,
                state=self.signals.state.emit,
            )
        except (TypeError, ValueError):
            self.signals.failed.emit("Não consegui retomar a ação após a confirmação.")
            return
        self.signals.finished.emit(result)


class MainWindow(QMainWindow):
    def __init__(
        self,
        action_registry: ActionRegistry,
        memory_service: MemoryService,
        ai_provider: AIProvider,
        tool_catalog: ToolCatalog,
    ) -> None:
        super().__init__()
        self._actions = action_registry
        self._memory = memory_service
        self._ai = ai_provider
        self._tools = tool_catalog
        self._planner = LyraPlanner()
        self._context = SessionContext(max_turns=12)
        self._perception = PerceptionContext(max_observations=8)
        self._personality = PersonalityContext()
        self._tool_loop = ToolLoopExecutor(
            ai_provider,
            action_registry,
            tool_catalog,
            perception=self._perception,
            personality=self._personality,
        )
        self._pool = QThreadPool.globalInstance()
        self._active_control: ExecutionControl | None = None
        self._task_timeline = TaskTimeline()
        self._active_direct_action: tuple[str, object] | None = None

        self.setWindowTitle("LYRA — executor local: THE HANDS")
        self.resize(760, 600)

        root = QWidget()
        layout = QVBoxLayout(root)

        header = QLabel("LYRA  ● ON")
        self.governed_mode_toggle = QCheckBox("Modo governado")
        self.governed_mode_toggle.setObjectName("theos_governed_mode_toggle")
        self.governed_mode_toggle.setToolTip(
            "Com o modo governado ligado, The Hands recusa toda ação que não veio do "
            "Phoenix, também as que só leem."
        )
        self.governed_mode_status = QLabel()
        self.governed_mode_status.setObjectName("theos_governed_mode_status")
        self.workflow_status = QLabel("Tarefa: ociosa")
        self.task_summary = QLabel(self._task_timeline.summary())
        self.task_summary.setObjectName("lyra_task_summary")
        self.task_summary.setToolTip(
            "Contagem e classificação segura do último evento, sem evidências brutas."
        )
        self.task_interruption_count = QLabel(
            self._task_timeline.interruption_count_label()
        )
        self.task_interruption_count.setObjectName("lyra_task_interruption_count")
        self.task_interruption_count.setToolTip(
            "Conta as interrupções apresentadas nos últimos 12 eventos, "
            "incluindo cancelamentos solicitados; não comprova efeitos."
        )
        self.task_interruption_breakdown = QLabel(
            self._task_timeline.interruption_breakdown_label()
        )
        self.task_interruption_breakdown.setObjectName(
            "lyra_task_interruption_breakdown"
        )
        self.task_interruption_breakdown.setToolTip(
            "Classificação dos últimos 12 eventos já reconhecidos, "
            "sem comprovar resultados ou efeitos."
        )
        self.task_timeline_toggle = QPushButton("Etapas da tarefa")
        self.task_timeline_toggle.setObjectName("lyra_task_timeline_toggle")
        self.task_timeline_toggle.setToolTip(
            "Mostra até 12 resumos recentes, sem pedidos ou evidências brutas."
        )
        self.task_timeline_jump_latest = QPushButton("Último evento")
        self.task_timeline_jump_latest.setObjectName(
            "lyra_task_timeline_jump_latest"
        )
        self.task_timeline_jump_latest.setToolTip(
            "Mostra o painel de etapas e navega ao fim da lista visível, "
            "sem alterar eventos, filtros ou tarefas."
        )
        self.task_timeline_jump_first = QPushButton("Primeiro evento")
        self.task_timeline_jump_first.setObjectName(
            "lyra_task_timeline_jump_first"
        )
        self.task_timeline_jump_first.setToolTip(
            "Mostra o painel de etapas e navega ao início da lista visível, "
            "sem alterar eventos, filtros ou tarefas."
        )
        self.task_timeline_page_previous = QPushButton("Página anterior")
        self.task_timeline_page_previous.setObjectName(
            "lyra_task_timeline_page_previous"
        )
        self.task_timeline_page_previous.setToolTip(
            "Volta uma página na lista de eventos visíveis, sem modificar o histórico."
        )
        self.task_timeline_page_next = QPushButton("Próxima página")
        self.task_timeline_page_next.setObjectName(
            "lyra_task_timeline_page_next"
        )
        self.task_timeline_page_next.setToolTip(
            "Avança uma página na lista de eventos visíveis, sem modificar o histórico."
        )
        self.task_timeline_jump_middle = QPushButton("Meio da lista")
        self.task_timeline_jump_middle.setObjectName(
            "lyra_task_timeline_jump_middle"
        )
        self.task_timeline_jump_middle.setToolTip(
            "Mostra o histórico visível e posiciona a rolagem no meio, "
            "sem alterar eventos, filtros ou tarefas (Ctrl+Shift+G)."
        )
        self.task_timeline_focus_shortcut = QShortcut(
            QKeySequence("Ctrl+Shift+H"), self
        )
        self.task_timeline_focus_shortcut.setObjectName(
            "lyra_task_timeline_focus_shortcut"
        )
        self.task_timeline_focus_shortcut.setContext(
            Qt.ShortcutContext.WindowShortcut
        )
        self.task_timeline_jump_middle_shortcut = QShortcut(
            QKeySequence("Ctrl+Shift+G"), self
        )
        self.task_timeline_jump_middle_shortcut.setObjectName(
            "lyra_task_timeline_jump_middle_shortcut"
        )
        self.task_timeline_jump_middle_shortcut.setContext(
            Qt.ShortcutContext.WindowShortcut
        )
        self.task_timeline_page_previous_shortcut = QShortcut(
            QKeySequence("Ctrl+Shift+PgUp"), self
        )
        self.task_timeline_page_previous_shortcut.setObjectName(
            "lyra_task_timeline_page_previous_shortcut"
        )
        self.task_timeline_page_previous_shortcut.setContext(
            Qt.ShortcutContext.WindowShortcut
        )
        self.task_timeline_page_next_shortcut = QShortcut(
            QKeySequence("Ctrl+Shift+PgDown"), self
        )
        self.task_timeline_page_next_shortcut.setObjectName(
            "lyra_task_timeline_page_next_shortcut"
        )
        self.task_timeline_page_next_shortcut.setContext(
            Qt.ShortcutContext.WindowShortcut
        )
        self.task_timeline_jump_first_shortcut = QShortcut(
            QKeySequence("Ctrl+Shift+Home"), self
        )
        self.task_timeline_jump_first_shortcut.setObjectName(
            "lyra_task_timeline_jump_first_shortcut"
        )
        self.task_timeline_jump_first_shortcut.setContext(
            Qt.ShortcutContext.WindowShortcut
        )
        self.task_timeline_jump_latest_shortcut = QShortcut(
            QKeySequence("Ctrl+Shift+End"), self
        )
        self.task_timeline_jump_latest_shortcut.setObjectName(
            "lyra_task_timeline_jump_latest_shortcut"
        )
        self.task_timeline_jump_latest_shortcut.setContext(
            Qt.ShortcutContext.WindowShortcut
        )
        self.task_timeline_toggle_shortcut = QShortcut(
            QKeySequence("Ctrl+Shift+E"), self
        )
        self.task_timeline_toggle_shortcut.setObjectName(
            "lyra_task_timeline_toggle_shortcut"
        )
        self.task_timeline_toggle_shortcut.setContext(
            Qt.ShortcutContext.WindowShortcut
        )
        self.task_timeline_view = QPlainTextEdit()
        self.task_timeline_view.setObjectName("lyra_task_timeline_view")
        self.task_timeline_view.setReadOnly(True)
        self.task_timeline_view.setMaximumHeight(144)
        self.task_timeline_view.setPlainText(self._task_timeline.display())
        self.task_timeline_view.hide()
        self.task_timeline_scroll_position = QLabel("Posição: sem rolagem")
        self.task_timeline_scroll_position.setObjectName(
            "lyra_task_timeline_scroll_position"
        )
        self.task_timeline_scroll_position.setToolTip(
            "Indica somente início, meio ou fim da lista visível, sem revelar eventos."
        )
        self.task_timeline_seek_percent = QSlider(Qt.Orientation.Horizontal)
        self.task_timeline_seek_percent.setObjectName("lyra_task_timeline_seek_percent")
        self.task_timeline_seek_percent.setAccessibleName(
            "Posição percentual da lista de eventos"
        )
        self.task_timeline_seek_percent.setRange(0, 100)
        self.task_timeline_seek_percent.setSingleStep(5)
        self.task_timeline_seek_percent.setPageStep(10)
        self.task_timeline_seek_percent.setToolTip(
            "Navegação visual de 0 a 100% no histórico visível, sem modificar eventos."
        )
        self.task_timeline_seek_percent_value = QLabel("0%")
        self.task_timeline_seek_percent_value.setObjectName(
            "lyra_task_timeline_seek_percent_value"
        )
        self.task_timeline_seek_percent_value.setAccessibleName(
            "Percentual atual do histórico de tarefas"
        )
        self.task_timeline_seek_percent_value.setToolTip(
            "Percentual calculado somente pela posição real de rolagem do Qt."
        )
        self.task_timeline_find_query = QLineEdit()
        self.task_timeline_find_query.setObjectName("lyra_task_timeline_find_query")
        self.task_timeline_find_query.setAccessibleName(
            "Buscar nos eventos atualmente visíveis"
        )
        self.task_timeline_find_query.setPlaceholderText("Buscar no histórico visível")
        self.task_timeline_find_query.setMaxLength(96)
        self.task_timeline_find_query.setToolTip(
            "Busca nos eventos visíveis sem IA ou persistência. "
            "Ctrl+Shift+F foca a busca."
        )
        self.task_timeline_find_focus_shortcut = QShortcut(
            QKeySequence("Ctrl+Shift+F"), self
        )
        self.task_timeline_find_focus_shortcut.setObjectName(
            "lyra_task_timeline_find_focus_shortcut"
        )
        self.task_timeline_find_focus_shortcut.setContext(
            Qt.ShortcutContext.WindowShortcut
        )
        self.task_timeline_find_next = QPushButton("Próxima ocorrência")
        self.task_timeline_find_next.setObjectName("lyra_task_timeline_find_next")
        self.task_timeline_find_next.setToolTip(
            "Localiza a próxima correspondência no histórico filtrado e reinicia do começo."
        )
        self.task_timeline_find_previous = QPushButton("Ocorrência anterior")
        self.task_timeline_find_previous.setObjectName(
            "lyra_task_timeline_find_previous"
        )
        self.task_timeline_find_previous.setAccessibleName(
            "Localizar ocorrência anterior no histórico visível"
        )
        self.task_timeline_find_previous.setToolTip(
            "Localiza a correspondência anterior no histórico filtrado e volta do começo ao fim."
        )
        self.task_timeline_find_clear = QPushButton("Limpar busca")
        self.task_timeline_find_clear.setObjectName("lyra_task_timeline_find_clear")
        self.task_timeline_find_clear.setAccessibleName(
            "Limpar consulta e seleção da busca no histórico visível"
        )
        self.task_timeline_find_clear.setToolTip(
            "Limpa consulta e seleção, preservando eventos e filtros; "
            "Esc no campo de busca."
        )
        self.task_timeline_find_escape_shortcut = QShortcut(
            QKeySequence("Escape"), self.task_timeline_find_query
        )
        self.task_timeline_find_escape_shortcut.setObjectName(
            "lyra_task_timeline_find_escape_shortcut"
        )
        self.task_timeline_find_escape_shortcut.setContext(
            Qt.ShortcutContext.WidgetShortcut
        )
        self.task_timeline_find_previous_shortcut = QShortcut(
            QKeySequence("Shift+Return"), self.task_timeline_find_query
        )
        self.task_timeline_find_previous_shortcut.setObjectName(
            "lyra_task_timeline_find_previous_shortcut"
        )
        self.task_timeline_find_previous_shortcut.setContext(
            Qt.ShortcutContext.WidgetShortcut
        )
        self.task_timeline_find_case_sensitive = QCheckBox("Aa exata")
        self.task_timeline_find_case_sensitive.setObjectName(
            "lyra_task_timeline_find_case_sensitive"
        )
        self.task_timeline_find_case_sensitive.setAccessibleName(
            "Diferenciar maiúsculas e minúsculas na busca da timeline"
        )
        self.task_timeline_find_case_sensitive.setToolTip(
            "Restringe a busca local à mesma capitalização, sem modificar eventos."
        )
        self.task_timeline_find_count = QLabel("Ocorrências: 0")
        self.task_timeline_find_count.setObjectName(
            "lyra_task_timeline_find_count"
        )
        self.task_timeline_find_count.setAccessibleName(
            "Quantidade de ocorrências no histórico filtrado"
        )
        self.task_timeline_find_count.setToolTip(
            "Contagem local limitada das correspondências; não consulta IA."
        )
        self.task_timeline_find_feedback = QLabel("Busca: inativa")
        self.task_timeline_find_feedback.setObjectName(
            "lyra_task_timeline_find_feedback"
        )
        self.task_timeline_find_feedback.setAccessibleName(
            "Estado da busca no histórico de tarefas visível"
        )
        self.task_timeline_find_feedback.setToolTip(
            "Distingue consulta vazia, ausência de resultados e resultados locais."
        )
        self.task_timeline_find_position = QLabel("Atual: 0")
        self.task_timeline_find_position.setObjectName(
            "lyra_task_timeline_find_position"
        )
        self.task_timeline_find_position.setAccessibleName(
            "Posição da ocorrência selecionada no histórico filtrado"
        )
        self.task_timeline_find_position.setToolTip(
            "Índice local e limitado da seleção atual; zero sem correspondência ativa."
        )
        timeline_scrollbar = self.task_timeline_view.verticalScrollBar()
        timeline_scrollbar.valueChanged.connect(
            self._refresh_task_timeline_scroll_position
        )
        timeline_scrollbar.rangeChanged.connect(
            self._refresh_task_timeline_scroll_position
        )
        self.task_timeline_seek_percent.valueChanged.connect(
            self._seek_task_timeline_percentage
        )
        self.task_timeline_interruptions_only = QCheckBox("Somente interrupções")
        self.task_timeline_interruptions_only.setObjectName(
            "lyra_task_timeline_interruptions_only"
        )
        self.task_timeline_interruptions_only.setToolTip(
            "Filtra somente os últimos 12 eventos apresentados; não apaga o histórico."
        )
        self.task_timeline_interruptions_shortcut = QShortcut(
            QKeySequence("Ctrl+Shift+I"), self
        )
        self.task_timeline_interruptions_shortcut.setObjectName(
            "lyra_task_timeline_interruptions_shortcut"
        )
        self.task_timeline_interruptions_shortcut.setContext(
            Qt.ShortcutContext.WindowShortcut
        )
        self.task_timeline_interruption_category = QComboBox()
        self.task_timeline_interruption_category.setObjectName(
            "lyra_task_timeline_interruption_category"
        )
        self.task_timeline_interruption_category.setToolTip(
            "Refina somente a visualização de interrupções reconhecidas; "
            "não altera eventos, contadores ou execução."
        )
        for label, category in (
            ("Todas", "all"),
            ("Pendentes", "pending"),
            ("Canceladas", "cancelled"),
            ("Falhas", "failed"),
        ):
            self.task_timeline_interruption_category.addItem(label, category)
        self.task_timeline_interruption_category_cycle_shortcut = QShortcut(
            QKeySequence("Ctrl+Shift+Y"), self
        )
        self.task_timeline_interruption_category_cycle_shortcut.setObjectName(
            "lyra_task_timeline_interruption_category_cycle_shortcut"
        )
        self.task_timeline_interruption_category_cycle_shortcut.setContext(
            Qt.ShortcutContext.WindowShortcut
        )
        self.task_timeline_filter_clear = QPushButton("Limpar filtros")
        self.task_timeline_filter_clear.setObjectName("lyra_task_timeline_filter_clear")
        self.task_timeline_filter_clear.setToolTip(
            "Volta ao histórico completo sem apagar eventos ou alterar tarefas "
            "(Ctrl+Shift+U)."
        )
        self.task_timeline_filter_clear_shortcut = QShortcut(
            QKeySequence("Ctrl+Shift+U"), self
        )
        self.task_timeline_filter_clear_shortcut.setObjectName(
            "lyra_task_timeline_filter_clear_shortcut"
        )
        self.task_timeline_filter_clear_shortcut.setContext(
            Qt.ShortcutContext.WindowShortcut
        )
        self.task_timeline_visible_count = QLabel(
            self._task_timeline.visible_entry_count_label(
                interruptions_only=False, category="all"
            )
        )
        self.task_timeline_visible_count.setObjectName("lyra_task_timeline_visible_count")
        self.task_timeline_visible_count.setToolTip(
            "Quantidade na lista atual de até 12 eventos; não comprova efeitos."
        )
        self.task_timeline_view_scope = QLabel(
            self._task_timeline.visible_view_scope_label(
                interruptions_only=False, category="all"
            )
        )
        self.task_timeline_view_scope.setObjectName("lyra_task_timeline_view_scope")
        self.task_timeline_view_scope.setToolTip(
            "Descreve apenas o filtro de apresentação ativo; não executa ações."
        )
        self.context_status = QLabel()
        self.context_status.setObjectName("lyra_context_status")
        self.chat = QPlainTextEdit()
        self.chat.setReadOnly(True)
        self.transcript_focus_shortcut = QShortcut(
            QKeySequence("Ctrl+Shift+M"), self
        )
        self.transcript_focus_shortcut.setObjectName("lyra_transcript_focus_shortcut")
        self.transcript_focus_shortcut.setContext(Qt.ShortcutContext.WindowShortcut)
        self._chat_base_font = QFont(self.chat.font())
        self.chat_follow = QCheckBox("Acompanhar novas mensagens")
        self.chat_follow.setObjectName("lyra_chat_follow")
        self.chat_follow.setToolTip(
            "Desmarque para manter a posicao de leitura durante novas respostas."
        )
        self.chat_follow.setChecked(True)
        self.chat_follow_toggle_shortcut = QShortcut(
            QKeySequence("Ctrl+Shift+A"), self
        )
        self.chat_follow_toggle_shortcut.setObjectName(
            "lyra_chat_follow_toggle_shortcut"
        )
        self.chat_follow_toggle_shortcut.setContext(
            Qt.ShortcutContext.WindowShortcut
        )
        self.chat_text_size = QComboBox()
        self.chat_text_size.setObjectName("lyra_chat_text_size")
        self.chat_text_size_cycle_shortcut = QShortcut(
            QKeySequence("Ctrl+Shift+T"), self
        )
        self.chat_text_size_cycle_shortcut.setObjectName(
            "lyra_chat_text_size_cycle_shortcut"
        )
        self.chat_text_size_cycle_shortcut.setContext(
            Qt.ShortcutContext.WindowShortcut
        )
        self.chat_text_size.setToolTip(
            "Altera somente a fonte do chat; nao altera o pedido enviado."
        )
        for label, size in (
            ("Sistema", None),
            ("Pequeno", 10),
            ("Normal", 12),
            ("Grande", 16),
        ):
            self.chat_text_size.addItem(label, size)
        self.chat_jump_start = QPushButton("Início")
        self.chat_jump_start.setObjectName("lyra_chat_jump_start")
        self.chat_jump_start_shortcut = QShortcut(
            QKeySequence("Ctrl+Shift+K"), self
        )
        self.chat_jump_start_shortcut.setObjectName(
            "lyra_chat_jump_start_shortcut"
        )
        self.chat_jump_start_shortcut.setContext(
            Qt.ShortcutContext.WindowShortcut
        )
        self.chat_jump_start.setToolTip("Ir ao início do chat sem alterar o acompanhamento.")
        self.chat_jump_end = QPushButton("Final")
        self.chat_jump_end.setObjectName("lyra_chat_jump_end")
        self.chat_jump_end_shortcut = QShortcut(
            QKeySequence("Ctrl+Shift+J"), self
        )
        self.chat_jump_end_shortcut.setObjectName(
            "lyra_chat_jump_end_shortcut"
        )
        self.chat_jump_end_shortcut.setContext(
            Qt.ShortcutContext.WindowShortcut
        )
        self.chat_jump_end.setToolTip("Ir ao final do chat sem alterar o acompanhamento.")
        self._last_find_query: str | None = None
        self.transcript_find = QLineEdit()
        self.transcript_find.setObjectName("lyra_transcript_find")
        self.transcript_find.setPlaceholderText("Localizar no chat...")
        self.transcript_find.setMaxLength(120)
        self.transcript_find_case_sensitive = QCheckBox("Diferenciar maiúsculas")
        self.transcript_find_case_sensitive.setObjectName(
            "lyra_transcript_find_case_sensitive"
        )
        self.transcript_find_case_sensitive_toggle_shortcut = QShortcut(
            QKeySequence("Ctrl+Shift+C"), self
        )
        self.transcript_find_case_sensitive_toggle_shortcut.setObjectName(
            "lyra_transcript_find_case_sensitive_toggle_shortcut"
        )
        self.transcript_find_case_sensitive_toggle_shortcut.setContext(
            Qt.ShortcutContext.WindowShortcut
        )
        self.transcript_find_case_sensitive.setToolTip(
            "Busca literal sensível a maiúsculas; padrão desativado."
        )
        self.transcript_find_whole_word = QCheckBox("Palavra inteira")
        self.transcript_find_whole_word.setObjectName(
            "lyra_transcript_find_whole_word"
        )
        self.transcript_find_whole_word_toggle_shortcut = QShortcut(
            QKeySequence("Ctrl+Shift+W"), self
        )
        self.transcript_find_whole_word_toggle_shortcut.setObjectName(
            "lyra_transcript_find_whole_word_toggle_shortcut"
        )
        self.transcript_find_whole_word_toggle_shortcut.setContext(
            Qt.ShortcutContext.WindowShortcut
        )
        self.transcript_find_whole_word.setToolTip(
            "Busca palavras completas; padrao desativado."
        )
        self.transcript_find_focus_shortcut = QShortcut(QKeySequence("Ctrl+F"), self)
        self.transcript_find_focus_shortcut.setObjectName(
            "lyra_transcript_find_focus_shortcut"
        )
        self.transcript_find_next_shortcut = QShortcut(QKeySequence("F3"), self)
        self.transcript_find_next_shortcut.setObjectName(
            "lyra_transcript_find_next_shortcut"
        )
        self.transcript_find_previous_shortcut = QShortcut(
            QKeySequence("Shift+F3"), self
        )
        self.transcript_find_previous_shortcut.setObjectName(
            "lyra_transcript_find_previous_shortcut"
        )
        self.transcript_find_clear = QPushButton("Limpar busca")
        self.transcript_find_clear.setObjectName("lyra_transcript_find_clear")
        self.transcript_find_clear_shortcut = QShortcut(
            QKeySequence("Ctrl+Shift+L"), self
        )
        self.transcript_find_clear_shortcut.setObjectName(
            "lyra_transcript_find_clear_shortcut"
        )
        self.transcript_find_clear_shortcut.setContext(
            Qt.ShortcutContext.WindowShortcut
        )
        self.transcript_find_clear.setToolTip(
            "Limpa somente a consulta e os indicadores, sem alterar os modos."
        )
        self.transcript_find_escape_shortcut = QShortcut(
            QKeySequence(Qt.Key.Key_Escape), self.transcript_find
        )
        self.transcript_find_escape_shortcut.setObjectName(
            "lyra_transcript_find_escape_shortcut"
        )
        self.transcript_find_escape_shortcut.setContext(
            Qt.ShortcutContext.WidgetShortcut
        )
        self.transcript_find_enter_next_shortcut = QShortcut(
            QKeySequence("Return"), self.transcript_find
        )
        self.transcript_find_enter_next_shortcut.setObjectName(
            "lyra_transcript_find_enter_next_shortcut"
        )
        self.transcript_find_enter_next_shortcut.setContext(
            Qt.ShortcutContext.WidgetShortcut
        )
        self.transcript_find_enter_previous_shortcut = QShortcut(
            QKeySequence("Shift+Return"), self.transcript_find
        )
        self.transcript_find_enter_previous_shortcut.setObjectName(
            "lyra_transcript_find_enter_previous_shortcut"
        )
        self.transcript_find_enter_previous_shortcut.setContext(
            Qt.ShortcutContext.WidgetShortcut
        )
        self.transcript_find_keypad_enter_next_shortcut = QShortcut(
            QKeySequence(Qt.Key.Key_Enter), self.transcript_find
        )
        self.transcript_find_keypad_enter_next_shortcut.setObjectName(
            "lyra_transcript_find_keypad_enter_next_shortcut"
        )
        self.transcript_find_keypad_enter_next_shortcut.setContext(
            Qt.ShortcutContext.WidgetShortcut
        )
        self.transcript_find_keypad_enter_previous_shortcut = QShortcut(
            QKeySequence("Shift+Enter"), self.transcript_find
        )
        self.transcript_find_keypad_enter_previous_shortcut.setObjectName(
            "lyra_transcript_find_keypad_enter_previous_shortcut"
        )
        self.transcript_find_keypad_enter_previous_shortcut.setContext(
            Qt.ShortcutContext.WidgetShortcut
        )
        self.transcript_find_next = QPushButton("Próximo")
        self.transcript_find_next.setObjectName("lyra_transcript_find_next")
        self.transcript_find_previous = QPushButton("Anterior")
        self.transcript_find_previous.setObjectName("lyra_transcript_find_previous")
        self.transcript_find_status = QLabel("Busca: pronta")
        self.transcript_find_status.setObjectName("lyra_transcript_find_status")
        self.transcript_match_count = QLabel("Ocorrências: —")
        self.transcript_match_count.setObjectName("lyra_transcript_match_count")
        self.transcript_match_position = QLabel("Posição: —")
        self.transcript_match_position.setObjectName("lyra_transcript_match_position")
        self.transcript_match_position.setToolTip(
            "Posicao da correspondencia selecionada; no maximo 256 resultados exatos."
        )
        self.transcript_match_count.setToolTip(
            "Contagem literal limitada a 256 correspondencias no chat visivel."
        )
        self.input = QLineEdit()
        self.input.setPlaceholderText("Diga algo...")
        self.input.setMaxLength(4096)
        self.composer_focus_shortcut = QShortcut(QKeySequence("Ctrl+M"), self)
        self.composer_focus_shortcut.setObjectName("lyra_composer_focus_shortcut")
        self.composer_focus_shortcut.setContext(Qt.ShortcutContext.WindowShortcut)
        self.composer_length_status = QLabel("Mensagem: 0/4096")
        self.composer_length_status.setObjectName("lyra_composer_length_status")
        self.composer_length_status.setToolTip(
            "O campo aceita ate 4096 caracteres; mostra apenas a contagem."
        )
        self._draft_recall_index: int | None = None
        self._draft_recall_original = ""
        self._draft_recall_items: tuple[str, ...] = ()
        self.draft_previous = QPushButton("Pedido anterior")
        self.draft_previous.setObjectName("lyra_draft_previous")
        self.draft_next = QPushButton("Pedido seguinte")
        self.draft_next.setObjectName("lyra_draft_next")
        self.send = QPushButton("Enviar")

        self.pause_task = QPushButton("Pausar")
        self.resume_task = QPushButton("Retomar")
        self.cancel_task = QPushButton("Cancelar")
        self.session_reset = QPushButton("Nova conversa")
        self.session_reset.setObjectName("lyra_session_reset")
        self.session_reset.setToolTip(
            "Limpa somente o histórico temporário da sessão e percepção."
        )

        self.personality_tone = QComboBox()
        self.personality_tone.setObjectName("lyra_personality_tone")
        for label, value in (
            ("Natural", PersonalityTone.NATURAL),
            ("Acolhedor", PersonalityTone.WARM),
            ("Calmo", PersonalityTone.CALM),
            ("Descontraído", PersonalityTone.PLAYFUL),
        ):
            self.personality_tone.addItem(label, value.value)

        self.personality_verbosity = QComboBox()
        self.personality_verbosity.setObjectName("lyra_personality_verbosity")
        for label, value in (
            ("Conciso", PersonalityVerbosity.CONCISE),
            ("Equilibrado", PersonalityVerbosity.BALANCED),
            ("Detalhado", PersonalityVerbosity.DETAILED),
        ):
            self.personality_verbosity.addItem(label, value.value)

        self.personality_formality = QComboBox()
        self.personality_formality.setObjectName("lyra_personality_formality")
        for label, value in (
            ("Casual", PersonalityFormality.CASUAL),
            ("Equilibrado", PersonalityFormality.BALANCED),
            ("Formal", PersonalityFormality.FORMAL),
        ):
            self.personality_formality.addItem(label, value.value)

        self.personality_reset = QPushButton("Restaurar estilo")
        self.personality_reset.setObjectName("lyra_personality_reset")
        self.personality_reset.setToolTip(
            "Estilo de resposta local; não altera ferramentas nem permissões."
        )
        personality_controls = QHBoxLayout()
        personality_controls.addWidget(QLabel("Tom"))
        personality_controls.addWidget(self.personality_tone)
        personality_controls.addWidget(QLabel("Detalhe"))
        personality_controls.addWidget(self.personality_verbosity)
        personality_controls.addWidget(QLabel("Formalidade"))
        personality_controls.addWidget(self.personality_formality)
        personality_controls.addWidget(self.personality_reset)
        self._sync_personality_controls()

        find_controls = QHBoxLayout()
        find_controls.addWidget(self.transcript_find, 1)
        find_controls.addWidget(self.transcript_find_clear)
        find_controls.addWidget(self.transcript_find_previous)
        find_controls.addWidget(self.transcript_find_next)
        find_controls.addWidget(self.transcript_find_status)
        find_controls.addWidget(self.transcript_match_count)
        find_controls.addWidget(self.transcript_match_position)

        chat_presentation_controls = QHBoxLayout()
        chat_presentation_controls.addWidget(self.chat_follow)
        chat_presentation_controls.addWidget(self.chat_jump_start)
        chat_presentation_controls.addWidget(self.chat_jump_end)
        chat_presentation_controls.addStretch(1)
        chat_presentation_controls.addWidget(QLabel("Tamanho do texto"))
        chat_presentation_controls.addWidget(self.chat_text_size)

        composer = QHBoxLayout()
        composer.addWidget(self.draft_previous)
        composer.addWidget(self.draft_next)
        composer.addWidget(self.input, 1)
        composer.addWidget(self.composer_length_status)
        composer.addWidget(self.send)

        controls = QHBoxLayout()
        controls.addWidget(self.pause_task)
        controls.addWidget(self.resume_task)
        controls.addWidget(self.cancel_task)
        controls.addWidget(self.session_reset)
        controls.addStretch(1)
        controls.addWidget(self.governed_mode_toggle)

        layout.addWidget(header)
        layout.addWidget(self.governed_mode_status)
        layout.addLayout(personality_controls)
        task_progress_controls = QHBoxLayout()
        task_progress_controls.addWidget(self.workflow_status, 1)
        task_progress_controls.addWidget(self.task_timeline_toggle)
        task_progress_controls.addWidget(self.task_timeline_jump_first)
        task_progress_controls.addWidget(self.task_timeline_jump_latest)
        layout.addLayout(task_progress_controls)
        layout.addWidget(self.task_summary)
        layout.addWidget(self.task_interruption_count)
        layout.addWidget(self.task_interruption_breakdown)
        layout.addWidget(self.task_timeline_visible_count)
        layout.addWidget(self.task_timeline_view_scope)
        interruption_filters = QHBoxLayout()
        interruption_filters.addWidget(self.task_timeline_interruptions_only)
        interruption_filters.addWidget(QLabel("Tipo"))
        interruption_filters.addWidget(self.task_timeline_interruption_category)
        interruption_filters.addWidget(self.task_timeline_filter_clear)
        interruption_filters.addStretch(1)
        layout.addLayout(interruption_filters)
        timeline_page_controls = QHBoxLayout()
        timeline_page_controls.addWidget(self.task_timeline_page_previous)
        timeline_page_controls.addWidget(self.task_timeline_page_next)
        timeline_page_controls.addWidget(self.task_timeline_jump_middle)
        timeline_page_controls.addWidget(self.task_timeline_seek_percent, 1)
        timeline_page_controls.addWidget(self.task_timeline_seek_percent_value)
        timeline_page_controls.addStretch(1)
        timeline_page_controls.addWidget(self.task_timeline_scroll_position)
        layout.addLayout(timeline_page_controls)
        timeline_find_controls = QHBoxLayout()
        timeline_find_controls.addWidget(self.task_timeline_find_query, 1)
        timeline_find_controls.addWidget(self.task_timeline_find_case_sensitive)
        timeline_find_controls.addWidget(self.task_timeline_find_next)
        timeline_find_controls.addWidget(self.task_timeline_find_previous)
        timeline_find_controls.addWidget(self.task_timeline_find_clear)
        timeline_find_controls.addWidget(self.task_timeline_find_count)
        timeline_find_controls.addWidget(self.task_timeline_find_position)
        timeline_find_controls.addWidget(self.task_timeline_find_feedback)
        layout.addLayout(timeline_find_controls)
        layout.addWidget(self.task_timeline_view)
        layout.addWidget(self.context_status)
        layout.addWidget(self.chat, 1)
        layout.addLayout(chat_presentation_controls)
        layout.addLayout(find_controls)
        layout.addWidget(self.transcript_find_case_sensitive)
        layout.addWidget(self.transcript_find_whole_word)
        layout.addLayout(composer)
        layout.addLayout(controls)

        self.setCentralWidget(root)

        # `clicked` comes only from the person, never from a refresh of the box.
        self.governed_mode_toggle.clicked.connect(self._on_governed_mode_clicked)
        self._governed_mode_timer = QTimer(self)
        self._governed_mode_timer.setInterval(_GOVERNED_MODE_REFRESH_MS)
        self._governed_mode_timer.timeout.connect(self._refresh_governed_mode)
        self._governed_mode_timer.start()

        self.send.clicked.connect(self._submit)
        self.input.returnPressed.connect(self._submit)
        self.composer_focus_shortcut.activated.connect(self._focus_composer)
        self.transcript_focus_shortcut.activated.connect(self._focus_transcript)
        self.input.textChanged.connect(self._on_composer_text_changed)
        self.input.textEdited.connect(self._clear_draft_recall_navigation)
        self.draft_previous.clicked.connect(self._recall_previous_draft)
        self.draft_next.clicked.connect(self._recall_next_draft)
        self.pause_task.clicked.connect(self._pause_active_task)
        self.resume_task.clicked.connect(self._resume_active_task)
        self.cancel_task.clicked.connect(self._cancel_active_task)
        self.session_reset.clicked.connect(self._reset_session_context)
        self.task_timeline_toggle.clicked.connect(self._toggle_task_timeline)
        self.task_timeline_find_focus_shortcut.activated.connect(
            self._focus_visible_task_timeline_find_shortcut
        )
        self.task_timeline_find_query.returnPressed.connect(
            self._find_next_visible_task_timeline_match
        )
        self.task_timeline_find_next.clicked.connect(
            self._find_next_visible_task_timeline_match
        )
        self.task_timeline_find_previous.clicked.connect(
            self._find_previous_visible_task_timeline_match
        )
        self.task_timeline_find_previous_shortcut.activated.connect(
            self._find_previous_visible_task_timeline_match_shortcut
        )
        self.task_timeline_find_clear.clicked.connect(
            self._clear_visible_task_timeline_find
        )
        self.task_timeline_find_escape_shortcut.activated.connect(
            self._clear_visible_task_timeline_find
        )
        self.task_timeline_find_case_sensitive.toggled.connect(
            self._refresh_visible_task_timeline_find_count
        )
        self.task_timeline_find_case_sensitive.toggled.connect(
            self._refresh_visible_task_timeline_find_position
        )
        self.task_timeline_find_query.textChanged.connect(
            self._refresh_visible_task_timeline_find_count
        )
        self.task_timeline_view.textChanged.connect(
            self._refresh_visible_task_timeline_find_count
        )
        self.task_timeline_find_query.textChanged.connect(
            self._refresh_visible_task_timeline_find_position
        )
        self.task_timeline_view.textChanged.connect(
            self._refresh_visible_task_timeline_find_position
        )
        self.task_timeline_view.cursorPositionChanged.connect(
            self._refresh_visible_task_timeline_find_position
        )
        self.task_timeline_jump_latest.clicked.connect(
            self._jump_to_latest_task_timeline_event
        )
        self.task_timeline_jump_first.clicked.connect(
            self._jump_to_first_task_timeline_event
        )
        self.task_timeline_page_previous.clicked.connect(
            self._page_task_timeline_previous
        )
        self.task_timeline_page_next.clicked.connect(
            self._page_task_timeline_next
        )
        self.task_timeline_jump_middle.clicked.connect(
            self._jump_to_middle_task_timeline_event
        )
        self.task_timeline_focus_shortcut.activated.connect(
            self._focus_task_timeline_shortcut
        )
        self.task_timeline_jump_middle_shortcut.activated.connect(
            self._jump_to_middle_task_timeline_event_shortcut
        )
        self.task_timeline_page_previous_shortcut.activated.connect(
            self._page_task_timeline_previous_shortcut
        )
        self.task_timeline_page_next_shortcut.activated.connect(
            self._page_task_timeline_next_shortcut
        )
        self.task_timeline_jump_first_shortcut.activated.connect(
            self._jump_to_first_task_timeline_event_shortcut
        )
        self.task_timeline_jump_latest_shortcut.activated.connect(
            self._jump_to_latest_task_timeline_event_shortcut
        )
        for timeline_keyboard_target in (
            self.input,
            self.transcript_find,
            self.chat,
            self.chat.viewport(),
            self.task_timeline_view,
            self.task_timeline_view.viewport(),
        ):
            timeline_keyboard_target.installEventFilter(self)
        self.task_timeline_toggle_shortcut.activated.connect(
            self._toggle_task_timeline_shortcut
        )
        self.task_timeline_interruptions_only.toggled.connect(
            self._refresh_task_timeline
        )
        self.task_timeline_interruption_category.currentIndexChanged.connect(
            self._refresh_task_timeline
        )
        self.task_timeline_interruption_category_cycle_shortcut.activated.connect(
            self._cycle_task_timeline_interruption_category_shortcut
        )
        self.task_timeline_filter_clear.clicked.connect(
            self._clear_task_timeline_filters
        )
        self.task_timeline_filter_clear_shortcut.activated.connect(
            self._clear_task_timeline_filters_shortcut
        )
        self.task_timeline_interruptions_shortcut.activated.connect(
            self._toggle_task_timeline_interruptions_shortcut
        )
        self.chat_follow.toggled.connect(self._on_chat_follow_toggled)
        self.chat_follow_toggle_shortcut.activated.connect(
            self._toggle_chat_follow_shortcut
        )
        self.chat_jump_start.clicked.connect(self._jump_to_chat_start)
        self.chat_jump_start_shortcut.activated.connect(
            self._jump_to_chat_start_shortcut
        )
        self.chat_jump_end.clicked.connect(self._jump_to_chat_end)
        self.chat_jump_end_shortcut.activated.connect(
            self._jump_to_chat_end_shortcut
        )
        self.chat_text_size.currentIndexChanged.connect(self._apply_chat_text_size)
        self.chat_text_size_cycle_shortcut.activated.connect(
            self._cycle_chat_text_size_shortcut
        )
        self.transcript_find.textChanged.connect(self._on_transcript_find_query_changed)
        self.transcript_find_clear.clicked.connect(self._clear_transcript_find)
        self.transcript_find_clear_shortcut.activated.connect(
            self._clear_transcript_find_shortcut
        )
        self.transcript_find_escape_shortcut.activated.connect(
            self._leave_transcript_find
        )
        self.transcript_find_enter_next_shortcut.activated.connect(
            self._find_next_in_transcript
        )
        self.transcript_find_enter_previous_shortcut.activated.connect(
            self._find_previous_in_transcript
        )
        self.transcript_find_keypad_enter_next_shortcut.activated.connect(
            self._find_next_in_transcript
        )
        self.transcript_find_keypad_enter_previous_shortcut.activated.connect(
            self._find_previous_in_transcript
        )
        self.transcript_find_case_sensitive.toggled.connect(
            self._on_transcript_find_mode_changed
        )
        self.transcript_find_case_sensitive_toggle_shortcut.activated.connect(
            self._toggle_transcript_find_case_sensitive_shortcut
        )
        self.transcript_find_whole_word.toggled.connect(
            self._on_transcript_find_mode_changed
        )
        self.transcript_find_whole_word_toggle_shortcut.activated.connect(
            self._toggle_transcript_find_whole_word_shortcut
        )
        self.transcript_find_focus_shortcut.activated.connect(
            self._focus_transcript_find
        )
        self.transcript_find_next_shortcut.activated.connect(
            self._find_next_in_transcript
        )
        self.transcript_find_previous_shortcut.activated.connect(
            self._find_previous_in_transcript
        )
        self.transcript_find_next.clicked.connect(self._find_next_in_transcript)
        self.transcript_find_previous.clicked.connect(self._find_previous_in_transcript)
        self.personality_tone.currentIndexChanged.connect(
            self._on_personality_controls_changed
        )
        self.personality_verbosity.currentIndexChanged.connect(
            self._on_personality_controls_changed
        )
        self.personality_formality.currentIndexChanged.connect(
            self._on_personality_controls_changed
        )
        self.personality_reset.clicked.connect(self._reset_personality_controls)

        self._update_task_controls(None)
        self._refresh_governed_mode()
        self._refresh_context_status()
        self._refresh_task_timeline_scroll_position()
        self._lyra("Pronta.")

    def _refresh_governed_mode(self) -> None:
        """Show the setting as it is now. Another window may have changed it."""

        mode = governed_mode()
        self.governed_mode_toggle.setChecked(mode.is_on)
        self.governed_mode_status.setText(_GOVERNED_MODE_LABELS[mode])

    def _on_governed_mode_clicked(self, wanted: bool) -> None:
        try:
            set_governed_mode(wanted)
        except OSError:
            self._lyra("Não consegui gravar o modo governado. Vale o que está escrito no alto.")
        self._refresh_governed_mode()

    @staticmethod
    def _task_timeline_scroll_position_text(
        value: int, minimum: int, maximum: int
    ) -> str:
        """Finite viewport-only vocabulary; no task text or evidence."""
        if (
            type(value) is not int
            or type(minimum) is not int
            or type(maximum) is not int
            or maximum < minimum
            or not minimum <= value <= maximum
        ):
            return "Posição: indisponível"
        if minimum == maximum:
            return "Posição: sem rolagem"
        if value == minimum:
            return "Posição: início"
        if value == maximum:
            return "Posição: fim"
        return "Posição: intermediária"

    def _refresh_task_timeline_scroll_position(self, *_signal_args: object) -> None:
        scrollbar = self.task_timeline_view.verticalScrollBar()
        value, minimum, maximum = (
            scrollbar.value(), scrollbar.minimum(), scrollbar.maximum()
        )
        self.task_timeline_scroll_position.setText(
            self._task_timeline_scroll_position_text(value, minimum, maximum)
        )
        percent = (
            0 if maximum <= minimum
            else (100 * (value - minimum) + (maximum - minimum) // 2)
            // (maximum - minimum)
        )
        slider = self.task_timeline_seek_percent
        was_blocked = slider.blockSignals(True)
        try:
            slider.setValue(max(0, min(100, percent)))
        finally:
            slider.blockSignals(was_blocked)
        self.task_timeline_seek_percent_value.setText(f"{slider.value()}%")

    def _seek_task_timeline_percentage(self, percent: int) -> None:
        """Bounded viewport seek, driven only by the current Qt scrollbar range."""
        if (
            type(percent) is not int or not 0 <= percent <= 100
            or not self.task_timeline_seek_percent.isEnabled()
            or not self.task_timeline_view.isEnabled()
        ):
            return
        if self.task_timeline_view.isHidden():
            self.task_timeline_view.show()
        scrollbar = self.task_timeline_view.verticalScrollBar()
        minimum, maximum = scrollbar.minimum(), scrollbar.maximum()
        target = minimum + ((maximum - minimum) * percent + 50) // 100
        scrollbar.setValue(target)
        self._refresh_task_timeline_scroll_position()

    def _visible_task_timeline_find_flags(self, *, backwards: bool = False):
        """Match the current window's optional local case sensitivity."""
        flags = (
            QTextDocument.FindFlag.FindCaseSensitively
            if self.task_timeline_find_case_sensitive.isChecked()
            else QTextDocument.FindFlag(0)
        )
        if backwards:
            flags |= QTextDocument.FindFlag.FindBackward
        return flags

    def _find_next_visible_task_timeline_match(self) -> None:
        """Find within the currently rendered read-only task events only."""
        if (
            not self.task_timeline_find_query.isEnabled()
            or not self.task_timeline_find_next.isEnabled()
            or not self.task_timeline_view.isEnabled()
        ):
            return
        query = self.task_timeline_find_query.text()
        if not query or len(query) > 96:
            return
        view = self.task_timeline_view
        flags = self._visible_task_timeline_find_flags()
        cursor = view.document().find(query, view.textCursor(), flags)
        if cursor.isNull():
            cursor = view.document().find(query, 0, flags)
        if cursor.isNull():
            return
        if view.isHidden():
            view.show()
        view.setTextCursor(cursor)
        view.ensureCursorVisible()

    def _find_previous_visible_task_timeline_match_shortcut(self) -> None:
        """Use the focused query's Shift+Enter for guarded reverse navigation."""
        if not self.task_timeline_find_previous_shortcut.isEnabled():
            return
        self._find_previous_visible_task_timeline_match()

    def _find_previous_visible_task_timeline_match(self) -> None:
        """Navigate backwards in the current filtered read-only Qt document."""
        if (
            not self.task_timeline_find_query.isEnabled()
            or not self.task_timeline_find_previous.isEnabled()
            or not self.task_timeline_view.isEnabled()
        ):
            return
        query = self.task_timeline_find_query.text()
        if not query or len(query) > 96:
            return
        view = self.task_timeline_view
        document = view.document()
        backwards = self._visible_task_timeline_find_flags(backwards=True)
        cursor = document.find(query, view.textCursor(), backwards)
        if cursor.isNull():
            last = QTextCursor(document)
            last.movePosition(QTextCursor.MoveOperation.End)
            cursor = document.find(query, last, backwards)
        if cursor.isNull():
            return
        if view.isHidden():
            view.show()
        view.setTextCursor(cursor)
        view.ensureCursorVisible()

    def _clear_visible_task_timeline_find(self) -> None:
        """Discard only the local find query and selection in this window."""
        if (
            not self.task_timeline_find_query.isEnabled()
            or not self.task_timeline_find_clear.isEnabled()
            or not self.task_timeline_view.isEnabled()
        ):
            return
        query = self.task_timeline_find_query.text()
        if not query or len(query) > 96:
            return
        self.task_timeline_find_query.clear()
        view = self.task_timeline_view
        cursor = view.textCursor()
        if cursor.hasSelection():
            cursor.clearSelection()
            view.setTextCursor(cursor)

    def _refresh_visible_task_timeline_find_count(self, _text: str = "") -> None:
        """Count only Qt document matches, bounded, without moving the cursor."""
        query = self.task_timeline_find_query.text()
        if not query or len(query) > 96:
            self.task_timeline_find_count.setText("Ocorrências: 0")
            self.task_timeline_find_feedback.setText("Busca: inativa")
            return
        document = self.task_timeline_view.document()
        flags = self._visible_task_timeline_find_flags()
        cursor = document.find(query, 0, flags)
        matches = 0
        while matches < 256 and not cursor.isNull():
            matches += 1
            cursor = document.find(query, cursor, flags)
        overflow = "+" if matches == 256 and not cursor.isNull() else ""
        self.task_timeline_find_count.setText(
            f"Ocorrências: {matches}{overflow}"
        )
        self.task_timeline_find_feedback.setText(
            "Busca: com ocorrências" if matches else "Busca: sem ocorrências"
        )

    def _refresh_visible_task_timeline_find_position(self, _text: str = "") -> None:
        """Report the selected Qt match ordinal, scanning at most 257 matches."""
        query = self.task_timeline_find_query.text()
        view = self.task_timeline_view
        current = view.textCursor()
        label = self.task_timeline_find_position
        if (
            not query or len(query) > 96 or not current.hasSelection()
            or (
                current.selectedText() != query
                if self.task_timeline_find_case_sensitive.isChecked()
                else current.selectedText().casefold() != query.casefold()
            )
        ):
            label.setText("Atual: 0")
            return
        document = view.document()
        flags = self._visible_task_timeline_find_flags()
        candidate = document.find(query, 0, flags)
        ordinal = 0
        while ordinal < 257 and not candidate.isNull():
            ordinal += 1
            if (
                candidate.selectionStart() == current.selectionStart()
                and candidate.selectionEnd() == current.selectionEnd()
            ):
                label.setText(f"Atual: {ordinal if ordinal <= 256 else '256+'}")
                return
            candidate = document.find(query, candidate, flags)
        label.setText("Atual: 256+" if not candidate.isNull() else "Atual: 0")

    def _refresh_task_timeline(self) -> None:
        if self.task_timeline_interruptions_only.isChecked():
            text = self._task_timeline.display_interruption_category(
                self.task_timeline_interruption_category.currentData()
            )
        else:
            text = self._task_timeline.display()
        self.task_timeline_view.setPlainText(text)
        self.task_summary.setText(self._task_timeline.summary())
        self.task_interruption_count.setText(
            self._task_timeline.interruption_count_label()
        )
        self.task_interruption_breakdown.setText(
            self._task_timeline.interruption_breakdown_label()
        )
        self.task_timeline_visible_count.setText(
            self._task_timeline.visible_entry_count_label(
                interruptions_only=self.task_timeline_interruptions_only.isChecked(),
                category=self.task_timeline_interruption_category.currentData(),
            )
        )
        self.task_timeline_view_scope.setText(
            self._task_timeline.visible_view_scope_label(
                interruptions_only=self.task_timeline_interruptions_only.isChecked(),
                category=self.task_timeline_interruption_category.currentData(),
            )
        )
        self._refresh_task_timeline_scroll_position()

    def _jump_to_first_task_timeline_event(self) -> None:
        """Explicit read-only navigation to the first visible task event."""
        if (
            not self.task_timeline_jump_first.isEnabled()
            or not self.task_timeline_view.isEnabled()
        ):
            return
        if self.task_timeline_view.isHidden():
            self.task_timeline_view.show()
        scrollbar = self.task_timeline_view.verticalScrollBar()
        scrollbar.setValue(scrollbar.minimum())

    def _jump_to_latest_task_timeline_event(self) -> None:
        """Explicit viewport navigation in the bounded read-only task timeline."""
        if (
            not self.task_timeline_jump_latest.isEnabled()
            or not self.task_timeline_view.isEnabled()
        ):
            return
        if self.task_timeline_view.isHidden():
            self.task_timeline_view.show()
        scrollbar = self.task_timeline_view.verticalScrollBar()
        scrollbar.setValue(scrollbar.maximum())

    def _page_task_timeline(self, direction: int) -> None:
        """Explicit, bounded viewport paging; never changes stored task events."""
        if type(direction) is not int or direction not in (-1, 1):
            return
        button = (
            self.task_timeline_page_previous
            if direction == -1 else self.task_timeline_page_next
        )
        if not button.isEnabled() or not self.task_timeline_view.isEnabled():
            return
        if self.task_timeline_view.isHidden():
            self.task_timeline_view.show()
        scrollbar = self.task_timeline_view.verticalScrollBar()
        shift = max(1, scrollbar.pageStep()) * direction
        target = max(scrollbar.minimum(), min(scrollbar.maximum(), scrollbar.value() + shift))
        scrollbar.setValue(target)

    def _page_task_timeline_previous(self) -> None:
        self._page_task_timeline(-1)

    def _page_task_timeline_next(self) -> None:
        self._page_task_timeline(1)

    def _jump_to_middle_task_timeline_event(self) -> None:
        """Explicit safe midpoint in the currently filtered Qt timeline viewport."""
        if (
            not self.task_timeline_jump_middle.isEnabled()
            or not self.task_timeline_view.isEnabled()
        ):
            return
        if self.task_timeline_view.isHidden():
            self.task_timeline_view.show()
        scrollbar = self.task_timeline_view.verticalScrollBar()
        minimum = scrollbar.minimum()
        maximum = scrollbar.maximum()
        scrollbar.setValue(minimum + (maximum - minimum) // 2)

    def _focus_visible_task_timeline_find_shortcut(self) -> None:
        """Focus the existing search field without changing task or find state."""
        if (
            not self.task_timeline_find_focus_shortcut.isEnabled()
            or not self.task_timeline_toggle.isEnabled()
            or not self.task_timeline_view.isEnabled()
            or not self.task_timeline_find_query.isEnabled()
        ):
            return
        if self.task_timeline_view.isHidden():
            self.task_timeline_view.show()
        self.task_timeline_find_query.setFocus()

    def _focus_task_timeline_shortcut(self) -> None:
        """Reveal and focus the read-only timeline without navigating or mutating it."""
        if (
            not self.task_timeline_focus_shortcut.isEnabled()
            or not self.task_timeline_toggle.isEnabled()
            or not self.task_timeline_view.isEnabled()
        ):
            return
        if self.task_timeline_view.isHidden():
            self.task_timeline_view.show()
        scrollbar = self.task_timeline_view.verticalScrollBar()
        previous_position = scrollbar.value()
        self.task_timeline_view.setFocus()
        scrollbar.setValue(previous_position)

    def _jump_to_middle_task_timeline_event_shortcut(self) -> None:
        """Keyboard midpoint reuses the existing guarded read-only button handler."""
        if (
            not self.task_timeline_jump_middle_shortcut.isEnabled()
            or not self.task_timeline_jump_middle.isEnabled()
            or not self.task_timeline_view.isEnabled()
        ):
            return
        self._jump_to_middle_task_timeline_event()

    def _page_task_timeline_previous_shortcut(self) -> None:
        """Keyboard paging shares the guarded previous-page button handler."""
        if (
            not self.task_timeline_page_previous_shortcut.isEnabled()
            or not self.task_timeline_page_previous.isEnabled()
            or not self.task_timeline_view.isEnabled()
        ):
            return
        self._page_task_timeline_previous()

    def _page_task_timeline_next_shortcut(self) -> None:
        """Keyboard paging shares the guarded next-page button handler."""
        if (
            not self.task_timeline_page_next_shortcut.isEnabled()
            or not self.task_timeline_page_next.isEnabled()
            or not self.task_timeline_view.isEnabled()
        ):
            return
        self._page_task_timeline_next()

    def _jump_to_first_task_timeline_event_shortcut(self) -> None:
        """Guarded keyboard route to the existing first-event handler."""
        if (
            not self.task_timeline_jump_first_shortcut.isEnabled()
            or not self.task_timeline_jump_first.isEnabled()
            or not self.task_timeline_view.isEnabled()
        ):
            return
        self._jump_to_first_task_timeline_event()

    def _jump_to_latest_task_timeline_event_shortcut(self) -> None:
        """Guarded keyboard route to the existing latest-event handler."""
        if (
            not self.task_timeline_jump_latest_shortcut.isEnabled()
            or not self.task_timeline_jump_latest.isEnabled()
            or not self.task_timeline_view.isEnabled()
        ):
            return
        self._jump_to_latest_task_timeline_event()

    def eventFilter(self, watched: QObject, event: QEvent) -> bool:
        """Preserve explicit timeline shortcuts over text-selection overrides.

        Qt text editors may reserve Ctrl+Shift+Home/End and PageUp/PageDown
        for native selection or scrolling. Intercept only the four explicit
        timeline shortcuts on this window's existing input/view widgets.
        """
        if watched not in (
            self.input,
            self.transcript_find,
            self.chat,
            self.chat.viewport(),
            self.task_timeline_view,
            self.task_timeline_view.viewport(),
        ) or event.type() not in (
            QEvent.Type.ShortcutOverride,
            QEvent.Type.KeyPress,
        ):
            return super().eventFilter(watched, event)
        required = (
            Qt.KeyboardModifier.ControlModifier
            | Qt.KeyboardModifier.ShiftModifier
        )
        if event.modifiers() != required:
            return super().eventFilter(watched, event)
        if event.key() == Qt.Key.Key_Home:
            shortcut = self.task_timeline_jump_first_shortcut
            button = self.task_timeline_jump_first
            action = self._jump_to_first_task_timeline_event_shortcut
        elif event.key() == Qt.Key.Key_End:
            shortcut = self.task_timeline_jump_latest_shortcut
            button = self.task_timeline_jump_latest
            action = self._jump_to_latest_task_timeline_event_shortcut
        elif event.key() == Qt.Key.Key_PageUp:
            shortcut = self.task_timeline_page_previous_shortcut
            button = self.task_timeline_page_previous
            action = self._page_task_timeline_previous_shortcut
        elif event.key() == Qt.Key.Key_PageDown:
            shortcut = self.task_timeline_page_next_shortcut
            button = self.task_timeline_page_next
            action = self._page_task_timeline_next_shortcut
        else:
            return super().eventFilter(watched, event)
        if not (
            shortcut.isEnabled()
            and button.isEnabled()
            and self.task_timeline_view.isEnabled()
        ):
            return super().eventFilter(watched, event)
        if event.type() == QEvent.Type.ShortcutOverride:
            event.ignore()
            return True
        if not watched.hasFocus():
            return super().eventFilter(watched, event)
        action()
        event.accept()
        return True

    def _toggle_task_timeline(self) -> None:
        if not self.task_timeline_toggle.isEnabled():
            return
        self.task_timeline_view.setHidden(
            not self.task_timeline_view.isHidden()
        )

    def _toggle_task_timeline_shortcut(self) -> None:
        if (
            not self.task_timeline_toggle.isEnabled()
            or not self.task_timeline_toggle_shortcut.isEnabled()
        ):
            return
        self._toggle_task_timeline()

    def _toggle_task_timeline_interruptions_shortcut(self) -> None:
        if (
            not self.task_timeline_interruptions_only.isEnabled()
            or not self.task_timeline_interruptions_shortcut.isEnabled()
        ):
            return
        self.task_timeline_interruptions_only.setChecked(
            not self.task_timeline_interruptions_only.isChecked()
        )

    def _cycle_task_timeline_interruption_category_shortcut(self) -> None:
        selector = self.task_timeline_interruption_category
        shortcut = self.task_timeline_interruption_category_cycle_shortcut
        if (
            not selector.isEnabled()
            or not shortcut.isEnabled()
            or selector.count() != 4
            or tuple(
                (selector.itemText(index), selector.itemData(index))
                for index in range(4)
            )
            != (
                ("Todas", "all"),
                ("Pendentes", "pending"),
                ("Canceladas", "cancelled"),
                ("Falhas", "failed"),
            )
        ):
            return
        index = selector.currentIndex()
        if index not in (0, 1, 2, 3):
            return
        selector.setCurrentIndex((index + 1) % 4)

    def _clear_task_timeline_filters_shortcut(self) -> None:
        """Window-local keyboard route to the existing fail-closed button action."""
        if (
            not self.task_timeline_filter_clear_shortcut.isEnabled()
            or not self.task_timeline_filter_clear.isEnabled()
        ):
            return
        self._clear_task_timeline_filters()

    def _clear_task_timeline_filters(self) -> None:
        """Explicit presentation-only reset; never delete timeline entries."""
        selector = self.task_timeline_interruption_category
        only = self.task_timeline_interruptions_only
        if (
            not self.task_timeline_filter_clear.isEnabled()
            or not selector.isEnabled()
            or not only.isEnabled()
            or selector.count() != 4
            or tuple(
                (selector.itemText(index), selector.itemData(index))
                for index in range(4)
            )
            != (
                ("Todas", "all"),
                ("Pendentes", "pending"),
                ("Canceladas", "cancelled"),
                ("Falhas", "failed"),
            )
            or selector.currentIndex() not in (0, 1, 2, 3)
        ):
            return
        # Reuse existing widget signals and _refresh_task_timeline.
        selector.setCurrentIndex(0)
        only.setChecked(False)

    def _refresh_context_status(self) -> None:
        self.context_status.setText(
            present_context_status(self._context, self._perception)
        )

    def _cycle_chat_text_size_shortcut(self) -> None:
        if (
            not self.chat_text_size.isEnabled()
            or not self.chat_text_size_cycle_shortcut.isEnabled()
            or self.chat_text_size.count() != 4
            or tuple(self.chat_text_size.itemData(i) for i in range(4))
            != (None, 10, 12, 16)
        ):
            return
        index = self.chat_text_size.currentIndex()
        if index not in (0, 1, 2, 3):
            return
        self.chat_text_size.setCurrentIndex((index + 1) % 4)

    def _apply_chat_text_size(self, _index: int) -> None:
        size = self.chat_text_size.currentData()
        if size is not None and (type(size) is not int or size not in (10, 12, 16)):
            return
        font = QFont(self._chat_base_font)
        if size is not None:
            font.setPointSize(size)
        self.chat.setFont(font)

    def _on_composer_text_changed(self, _text: str) -> None:
        self.composer_length_status.setText(
            f"Mensagem: {len(self.input.text())}/4096"
        )

    def _on_transcript_find_query_changed(self, _text: str) -> None:
        self.transcript_match_count.setText("Ocorrências: —")
        self.transcript_match_position.setText("Posição: —")
        self._last_find_query = None
        self.transcript_find_status.setText("Busca: pronta")

    def _toggle_transcript_find_whole_word_shortcut(self) -> None:
        if (
            not self.transcript_find.isEnabled()
            or not self.transcript_find_whole_word.isEnabled()
            or not self.transcript_find_whole_word_toggle_shortcut.isEnabled()
        ):
            return
        self.transcript_find_whole_word.setChecked(
            not self.transcript_find_whole_word.isChecked()
        )

    def _toggle_transcript_find_case_sensitive_shortcut(self) -> None:
        if (
            not self.transcript_find.isEnabled()
            or not self.transcript_find_case_sensitive.isEnabled()
            or not self.transcript_find_case_sensitive_toggle_shortcut.isEnabled()
        ):
            return
        self.transcript_find_case_sensitive.setChecked(
            not self.transcript_find_case_sensitive.isChecked()
        )

    def _on_transcript_find_mode_changed(self, _checked: bool) -> None:
        self._on_transcript_find_query_changed("")

    def _clear_transcript_find_shortcut(self) -> None:
        if (
            not self.transcript_find.isEnabled()
            or not self.transcript_find_clear.isEnabled()
            or not self.transcript_find_clear_shortcut.isEnabled()
        ):
            return
        self._clear_transcript_find()

    def _clear_transcript_find(self) -> None:
        if (
            not self.transcript_find.isEnabled()
            or not self.transcript_find_clear.isEnabled()
        ):
            return
        if self.transcript_find.text():
            self.transcript_find.clear()
        else:
            self._on_transcript_find_query_changed("")

    def _leave_transcript_find(self) -> None:
        if (
            not self.transcript_find.isEnabled()
            or not self.input.isEnabled()
            or not self.transcript_find.hasFocus()
        ):
            return
        self.input.setFocus()

    def _focus_transcript(self) -> None:
        if not self.chat.isEnabled() or not self.transcript_focus_shortcut.isEnabled():
            return
        self.chat.setFocus()

    def _focus_composer(self) -> None:
        if not self.input.isEnabled():
            return
        self.input.setFocus()

    def _focus_transcript_find(self) -> None:
        if not self.transcript_find.isEnabled():
            return
        self.transcript_find.setFocus()

    def _find_next_in_transcript(self) -> None:
        self._find_in_transcript(backward=False)

    def _find_previous_in_transcript(self) -> None:
        self._find_in_transcript(backward=True)

    def _find_in_transcript(self, *, backward: bool) -> None:
        if not self.transcript_find.isEnabled():
            return
        query = self.transcript_find.text().strip()
        if not query:
            self.transcript_match_count.setText("Ocorrências: —")
            self.transcript_match_position.setText("Posição: —")
            self.transcript_find_status.setText("Busca: informe termo")
            return
        if len(query) > 120:
            self.transcript_match_count.setText("Ocorrências: indisponível")
            self.transcript_match_position.setText("Posição: indisponível")
            self.transcript_find_status.setText("Busca: termo acima do limite")
            return
        if len(self.chat.toPlainText()) > 65536:
            self.transcript_match_count.setText("Ocorrências: indisponível")
            self.transcript_match_position.setText("Posição: indisponível")
            self.transcript_find_status.setText("Busca: conversa acima do limite")
            return
        direction = (
            QTextCursor.MoveOperation.End if backward else QTextCursor.MoveOperation.Start
        )
        if query != self._last_find_query:
            self.chat.moveCursor(direction)
        flags = QTextDocument.FindFlag(0)
        if self.transcript_find_case_sensitive.isChecked():
            flags |= QTextDocument.FindFlag.FindCaseSensitively
        if self.transcript_find_whole_word.isChecked():
            flags |= QTextDocument.FindFlag.FindWholeWords
        if backward:
            flags |= QTextDocument.FindFlag.FindBackward
        found = self.chat.find(query, flags)
        if not found:
            self.chat.moveCursor(direction)
            found = self.chat.find(query, flags)
        self._last_find_query = query
        self._update_transcript_match_count(
            query,
            self.chat.textCursor().selectionStart() if found else None,
        )
        self.transcript_find_status.setText(
            "Busca: resultado selecionado" if found else "Busca: nenhum resultado"
        )

    def _update_transcript_match_count(
        self, query: str, selected_start: int | None = None
    ) -> None:
        document = self.chat.document()
        cursor = QTextCursor(document)
        cursor.movePosition(QTextCursor.MoveOperation.Start)
        matches = 0
        rank: int | None = None
        flags = QTextDocument.FindFlag(0)
        if self.transcript_find_case_sensitive.isChecked():
            flags |= QTextDocument.FindFlag.FindCaseSensitively
        if self.transcript_find_whole_word.isChecked():
            flags |= QTextDocument.FindFlag.FindWholeWords
        while matches <= 256:
            cursor = document.find(query, cursor, flags)
            if cursor.isNull():
                self.transcript_match_count.setText(f"Ocorrências: {matches}")
                if rank is None:
                    self.transcript_match_position.setText("Posição: —")
                else:
                    self.transcript_match_position.setText(
                        f"Posição: {rank} de {matches}"
                    )
                return
            matches += 1
            if selected_start is not None and cursor.selectionStart() == selected_start:
                rank = matches
        self.transcript_match_count.setText("Ocorrências: 256+")
        if rank is not None and rank <= 256:
            self.transcript_match_position.setText(f"Posição: {rank} de 256+")
        elif selected_start is not None:
            self.transcript_match_position.setText("Posição: >256 de 256+")
        else:
            self.transcript_match_position.setText("Posição: —")

    def _clear_draft_recall_navigation(self, _text: str = "") -> None:
        self._draft_recall_index = None
        self._draft_recall_original = ""
        self._draft_recall_items = ()

    def _recall_previous_draft(self) -> None:
        self._browse_draft_history(older=True)

    def _recall_next_draft(self) -> None:
        self._browse_draft_history(older=False)

    def _browse_draft_history(self, *, older: bool) -> None:
        if not self.input.isEnabled():
            return
        current = self._draft_recall_index
        if older:
            if current is None:
                items = recallable_user_drafts(self._context)
                if not items:
                    return
                self._draft_recall_items = items
                self._draft_recall_original = self.input.text()
                current = len(items) - 1
            elif current > 0:
                current -= 1
            else:
                return
            self._draft_recall_index = current
            self.input.setText(self._draft_recall_items[current])
            return
        if current is None:
            return
        if current < len(self._draft_recall_items) - 1:
            current += 1
            self._draft_recall_index = current
            self.input.setText(self._draft_recall_items[current])
            return
        original = self._draft_recall_original
        self._clear_draft_recall_navigation()
        self.input.setText(original)

    def _jump_to_chat_start_shortcut(self) -> None:
        if (
            not self.chat.isEnabled()
            or not self.chat_jump_start.isEnabled()
            or not self.chat_jump_start_shortcut.isEnabled()
        ):
            return
        self._jump_to_chat_start()

    def _jump_to_chat_start(self) -> None:
        scrollbar = self.chat.verticalScrollBar()
        scrollbar.setValue(scrollbar.minimum())

    def _jump_to_chat_end_shortcut(self) -> None:
        if (
            not self.chat.isEnabled()
            or not self.chat_jump_end.isEnabled()
            or not self.chat_jump_end_shortcut.isEnabled()
        ):
            return
        self._jump_to_chat_end()

    def _jump_to_chat_end(self) -> None:
        scrollbar = self.chat.verticalScrollBar()
        scrollbar.setValue(scrollbar.maximum())

    def _toggle_chat_follow_shortcut(self) -> None:
        if (
            not self.chat_follow.isEnabled()
            or not self.chat_follow_toggle_shortcut.isEnabled()
        ):
            return
        self.chat_follow.setChecked(not self.chat_follow.isChecked())

    def _on_chat_follow_toggled(self, enabled: bool) -> None:
        if enabled:
            scrollbar = self.chat.verticalScrollBar()
            scrollbar.setValue(scrollbar.maximum())

    def _append_chat(self, speaker: str, text: str) -> None:
        scrollbar = self.chat.verticalScrollBar()
        frozen_position = (
            None if self.chat_follow.isChecked() else scrollbar.value()
        )
        self.chat.appendPlainText(f"{speaker}\n{text}\n")
        if frozen_position is None:
            scrollbar.setValue(scrollbar.maximum())
        else:
            scrollbar.setValue(min(frozen_position, scrollbar.maximum()))

    def _you(self, text: str) -> None:
        self._append_chat("Você", text)

    def _lyra(self, text: str, *, remember_in_session: bool = False) -> None:
        self._append_chat("LYRA", text)
        if remember_in_session:
            self._context.add_assistant(text)
            self._refresh_context_status()

    def _set_busy(self, busy: bool) -> None:
        self.input.setEnabled(not busy)
        self.composer_focus_shortcut.setEnabled(not busy)
        self.transcript_focus_shortcut.setEnabled(not busy)
        self.chat_follow_toggle_shortcut.setEnabled(not busy)
        self.chat_text_size_cycle_shortcut.setEnabled(not busy)
        self.send.setEnabled(not busy)
        self.session_reset.setEnabled(not busy)
        self.transcript_find.setEnabled(not busy)
        self.transcript_find_clear.setEnabled(not busy)
        self.transcript_find_clear_shortcut.setEnabled(not busy)
        self.transcript_find_escape_shortcut.setEnabled(not busy)
        self.transcript_find_enter_next_shortcut.setEnabled(not busy)
        self.transcript_find_enter_previous_shortcut.setEnabled(not busy)
        self.transcript_find_keypad_enter_next_shortcut.setEnabled(not busy)
        self.transcript_find_keypad_enter_previous_shortcut.setEnabled(not busy)
        self.transcript_find_case_sensitive.setEnabled(not busy)
        self.transcript_find_case_sensitive_toggle_shortcut.setEnabled(not busy)
        self.transcript_find_whole_word.setEnabled(not busy)
        self.transcript_find_whole_word_toggle_shortcut.setEnabled(not busy)
        self.transcript_find_focus_shortcut.setEnabled(not busy)
        self.transcript_find_next_shortcut.setEnabled(not busy)
        self.transcript_find_previous_shortcut.setEnabled(not busy)
        self.transcript_find_next.setEnabled(not busy)
        self.transcript_find_previous.setEnabled(not busy)
        self.draft_previous.setEnabled(not busy)
        self.draft_next.setEnabled(not busy)
        self.personality_tone.setEnabled(not busy)
        self.personality_verbosity.setEnabled(not busy)
        self.personality_formality.setEnabled(not busy)
        self.personality_reset.setEnabled(not busy)
        if not busy:
            self.input.setFocus()

    def _sync_personality_controls(self) -> None:
        snapshot = self._personality.snapshot()
        for control, value in (
            (self.personality_tone, snapshot.tone.value),
            (self.personality_verbosity, snapshot.verbosity.value),
            (self.personality_formality, snapshot.formality.value),
        ):
            index = control.findData(value)
            if index < 0:
                raise RuntimeError("personality control lacks a required finite value")
            was_blocked = control.blockSignals(True)
            try:
                control.setCurrentIndex(index)
            finally:
                control.blockSignals(was_blocked)

    def _on_personality_controls_changed(self, _index: int) -> None:
        try:
            tone = PersonalityTone(self.personality_tone.currentData())
            verbosity = PersonalityVerbosity(self.personality_verbosity.currentData())
            formality = PersonalityFormality(self.personality_formality.currentData())
        except (TypeError, ValueError):
            self._sync_personality_controls()
            return
        self._personality.update(
            tone=tone,
            verbosity=verbosity,
            formality=formality,
        )

    def _reset_personality_controls(self) -> None:
        self._personality.reset()
        self._sync_personality_controls()

    def _reset_session_context(self) -> None:
        if not self.session_reset.isEnabled():
            return
        choice = QMessageBox.question(
            self,
            "LYRA — nova conversa",
            "Iniciar uma nova conversa?\n\n"
            "Isso limpa o chat e o contexto temporário da sessão e percepção. "
            "Memórias salvas e preferências de estilo serão preservadas.",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if choice != QMessageBox.StandardButton.Yes:
            return
        self._context.clear()
        self._perception.clear()
        self.chat.clear()
        self.chat_follow.setChecked(True)
        self.chat_text_size.setCurrentIndex(0)
        self._clear_draft_recall_navigation()
        self.transcript_find_case_sensitive.setChecked(False)
        self.transcript_find_whole_word.setChecked(False)
        self.transcript_find.clear()
        self._on_transcript_find_query_changed("")
        self.input.clear()
        self.workflow_status.setText("Tarefa: ociosa")
        self._active_direct_action = None
        self._task_timeline.clear()
        self._refresh_task_timeline()
        self._lyra("Nova conversa iniciada.")
        self._refresh_context_status()

    def _update_task_controls(
        self,
        status: ExecutionStatus | None,
    ) -> None:
        self.pause_task.setEnabled(status is ExecutionStatus.RUNNING)
        self.resume_task.setEnabled(status is ExecutionStatus.PAUSED)
        self.cancel_task.setEnabled(
            status in {ExecutionStatus.RUNNING, ExecutionStatus.PAUSED}
        )

    def _available_ai_tools(self) -> tuple[ToolDefinition, ...]:
        return tuple(
            definition
            for definition in self._tools.definitions()
            if self._actions.contains(definition.name)
        )

    def _submit(self) -> None:
        if not self.input.isEnabled():
            return
        text = self.input.text().strip()
        if not text or len(text) > 4096:
            return

        history = self._context.provider_snapshot()
        self._context.add_user(text)
        self._clear_draft_recall_navigation()
        self._refresh_context_status()
        self.input.clear()
        self._you(text)

        plan = self._planner.plan(text)

        if plan.kind is PlanKind.MEMORY:
            memory_intent = plan.memory_intent
            if memory_intent is None:
                raise RuntimeError("memory plan missing memory intent")

            if memory_intent.kind is MemoryIntentKind.REMEMBER:
                self._memory.remember(memory_intent.text)
                self._lyra("Memória salva.", remember_in_session=True)
                return

            results = self._memory.recall(memory_intent.text, limit=3)
            if not results:
                self._lyra(
                    "Não encontrei nada na memória sobre isso.",
                    remember_in_session=True,
                )
                return
            remembered = "\n".join(
                f"• {record.content}"
                for record in results
                if record.content is not None
            )
            self._lyra(
                f"Eu lembro:\n{remembered}",
                remember_in_session=True,
            )
            return

        if plan.kind is PlanKind.ACTION:
            request = plan.action_request
            if request is None:
                raise RuntimeError("action plan missing action request")
            self._handle_direct_action(request)
            return

        self._start_tool_task(
            text,
            history,
        )

    def _start_tool_task(
        self,
        text: str,
        history: tuple[ConversationTurn, ...],
    ) -> None:
        self._active_direct_action = None
        self._task_timeline.clear()
        self._refresh_task_timeline()
        self._lyra("Pensando...")
        self._set_busy(True)

        control = ExecutionControl()
        self._active_control = control
        self._update_task_controls(control.status)

        worker = ToolLoopWorker(
            self._tool_loop,
            text,
            history,
            self._available_ai_tools(),
            control,
        )
        worker.signals.progress.connect(self._on_tool_progress)
        worker.signals.state.connect(self._on_tool_state)
        worker.signals.finished.connect(self._on_tool_loop_result)
        worker.signals.failed.connect(self._on_ai_failure)
        self._pool.start(worker)

    def _pause_active_task(self) -> None:
        control = self._active_control
        if control is not None and control.pause():
            self._update_task_controls(control.status)
            self._lyra("Tarefa pausada.")

    def _resume_active_task(self) -> None:
        control = self._active_control
        if control is not None and control.resume():
            self._update_task_controls(control.status)
            self._lyra("Tarefa retomada.")

    def _cancel_active_task(self) -> None:
        control = self._active_control
        if control is not None and control.cancel():
            self._update_task_controls(control.status)
            self._record_task_interruption(TaskInterruptionKind.CANCEL_REQUESTED)
            self._lyra("Cancelamento solicitado.")

    def _finish_tool_task(self) -> None:
        self._active_control = None
        self._update_task_controls(None)
        self._set_busy(False)
        self._refresh_context_status()

    def _handle_direct_action(self, request: ActionRequest) -> None:
        risk = self._actions.risk_for(request)
        if requires_confirmation(risk):
            decision = self._confirm_action(request, risk)
            if decision is None:
                return
            if not decision:
                self._lyra("Ação cancelada.", remember_in_session=True)
                return

        app = str(request.arguments.get("application", "aplicativo"))
        self._lyra(f"Abrindo {app}...")
        self._start_action(request)

    @staticmethod
    def _action_subject(request: ActionRequest) -> str:
        pid = request.arguments.get("pid")
        if isinstance(pid, int) and not isinstance(pid, bool) and pid > 0:
            return f"PID {pid}"

        for key in (
            "application",
            "path",
            "source",
            "destination",
            "query",
            "root",
        ):
            value = request.arguments.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
        return request.action

    def _confirm_action(
        self,
        request: ActionRequest,
        risk: ActionRisk,
    ) -> bool | None:
        subject = self._action_subject(request)
        preview = self._actions.confirmation_preview_for(request)
        preview_text = ""

        if preview is not None:
            if not preview.allowed:
                self._lyra(f"Prévia local bloqueou a ação:\n{preview.text}")
                return None
            preview_text = preview.text
            self._lyra(f"Prévia local da alteração:\n{preview_text}")

        self._lyra(
            f"Confirmação necessária para {request.action}: {subject} "
            f"({risk.value})."
        )
        dialog_text = (
            f"Autorizar esta ação?\n\n"
            f"{request.action}: {subject}\n"
            f"Risco: {risk.value}"
        )
        if preview_text:
            dialog_text += f"\n\nPrévia local:\n{preview_text}"

        choice = QMessageBox.question(
            self,
            "LYRA — confirmação necessária",
            dialog_text,
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        approved = choice == QMessageBox.StandardButton.Yes
        if approved and preview is not None:
            request.arguments.update(preview.execution_guard)
        return approved

    def _record_task_interruption(self, kind: TaskInterruptionKind) -> None:
        if self._active_control is None:
            return
        view = present_task_interruption(kind)
        if view is None:
            return
        self.workflow_status.setText(view.text)
        if self._task_timeline.record(view):
            self._refresh_task_timeline()

    def _record_direct_action_progress(self, view: HostWorkflowProgressView | None) -> None:
        if view is None:
            return
        self.workflow_status.setText(view.text)
        if self._task_timeline.record(view):
            self._refresh_task_timeline()

    def _start_action(self, request: ActionRequest) -> None:
        self._active_direct_action = (request.action, request.request_id)
        self._task_timeline.clear()
        self._refresh_task_timeline()
        self._record_direct_action_progress(
            present_direct_action_progress(request.action)
        )
        self._set_busy(True)
        worker = ActionWorker(self._actions, request)
        worker.signals.finished.connect(self._on_action_result)
        self._pool.start(worker)

    def _on_action_result(self, result: object) -> None:
        active = self._active_direct_action
        if not isinstance(result, ActionResult):
            return
        if active is None and self._active_control is not None:
            return
        if active is not None and result.request_id != active[1]:
            return
        self._active_direct_action = None
        if active is not None:
            self._record_direct_action_progress(
                present_direct_action_progress(active[0], result=result)
            )
        self._lyra(result.message, remember_in_session=True)
        self._set_busy(False)

    def _on_tool_progress(self, message: str) -> None:
        self._lyra(message, remember_in_session=True)

    def _on_tool_state(self, state: object) -> None:
        if not isinstance(state, LyraRunState):
            return
        view = present_run_state(state)
        self.workflow_status.setText(view.text)
        if self._task_timeline.record(view):
            self._refresh_task_timeline()

    def _on_tool_loop_result(self, result: object) -> None:
        if not isinstance(result, ToolLoopResult):
            self._record_task_interruption(TaskInterruptionKind.INVALID_RESULT)
            self._lyra("O loop de ferramentas retornou um resultado inválido.")
            self._finish_tool_task()
            return

        pending = result.pending_confirmation
        if pending is not None:
            decision = self._confirm_action(
                pending.request,
                pending.risk,
            )
            if decision is None:
                self._finish_tool_task()
                return
            self._resume_tool_loop(pending, approved=decision)
            return

        if result.final_reply is not None:
            self._lyra(result.final_reply, remember_in_session=True)

        if result.error is not None:
            self._lyra(result.error, remember_in_session=True)

        self._finish_tool_task()

    def _resume_tool_loop(
        self,
        pending: PendingActionConfirmation,
        *,
        approved: bool,
    ) -> None:
        control = self._active_control
        if control is None:
            self._lyra("Não há uma tarefa ativa para retomar.")
            self._finish_tool_task()
            return

        worker = ToolLoopResumeWorker(
            self._tool_loop,
            pending,
            control,
            approved=approved,
        )
        worker.signals.progress.connect(self._on_tool_progress)
        worker.signals.state.connect(self._on_tool_state)
        worker.signals.finished.connect(self._on_tool_loop_result)
        worker.signals.failed.connect(self._on_ai_failure)
        self._pool.start(worker)

    def _on_ai_failure(self, message: str) -> None:
        self._record_task_interruption(TaskInterruptionKind.PROCESSING_FAILED)
        self._lyra(message)
        self._finish_tool_task()
