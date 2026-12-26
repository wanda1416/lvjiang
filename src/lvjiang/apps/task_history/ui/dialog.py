"""统一任务历史与批量历史查询窗口。"""
from __future__ import annotations

import json
from collections import Counter
from datetime import date, datetime
from typing import TypeGuard

from loguru import logger
from PyQt6.QtCore import QDate, Qt
from PyQt6.QtWidgets import (
    QAbstractItemView,
    QComboBox,
    QDateEdit,
    QDialog,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QMessageBox,
    QPushButton,
    QSpinBox,
    QSplitter,
    QTableWidget,
    QTableWidgetItem,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from lvjiang.core.config import load_ui_page_state, update_ui_page_state
from lvjiang.core.history.daily import (
    BatchRunRecord,
    TaskRunRecord,
    resolve_history_path,
)
from lvjiang.i18n import tr, tr_label
from lvjiang.ui.execution.history_viewer import HistoryViewer
from lvjiang.ui.widgets.button_styles import (
    apply_button_style,
    apply_compact_button_style,
    fit_button_width,
)
from lvjiang.ui.widgets.combo_box import AutoWidthComboBox, ComboWidthMode
from lvjiang.ui.widgets.layout_helpers import set_status_tone

from ..core.repository import TaskHistoryRepository

_STATUS_LABELS = {
    "running": tr("进行中"), "completed": tr("已完成"),
    "interrupted": tr("已中断"), "failed": tr("失败"),
    "skipped": tr("跳过"),
}
_SOURCE_LABELS = {"ondevice": tr("手机独立执行"), "single": tr("单独运行"), "batch": tr("批量运行")}
_SCOPE_LABELS = {"daily": tr("日常"), "dedicated": tr("专用")}
_LINK_BUTTON_STYLE = (
    "QPushButton { background: transparent; border: none; "
    "color: palette(link); padding: 0 2px; }"
    "QPushButton:hover { text-decoration: underline; }"
    "QPushButton:pressed { color: palette(highlight); }"
)


class _HistoryChoices(QWidget):
    """历史候选的搜索只影响可见性，勾选值始终保留。"""

    def __init__(self, title: str):
        super().__init__()
        self._title = title
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        header = QHBoxLayout()
        self._label = QLabel()
        header.addWidget(self._label, 1)
        clear = QPushButton(tr("清除"))
        clear.setCursor(Qt.CursorShape.PointingHandCursor)
        clear.setStyleSheet(_LINK_BUTTON_STYLE)
        clear.setToolTip(tr("清除勾选，改为全部"))
        clear.clicked.connect(self.clear_checks)
        header.addWidget(clear)
        layout.addLayout(header)
        self.search = QLineEdit()
        self.search.setPlaceholderText(tr("搜索") + title)
        self.search.setClearButtonEnabled(True)
        self.search.textChanged.connect(self._filter)
        layout.addWidget(self.search)
        self.items = QListWidget()
        self.items.setSelectionMode(QAbstractItemView.SelectionMode.NoSelection)
        self.items.setMinimumHeight(self.items.fontMetrics().height() * 4 + self.items.frameWidth() * 2)
        self.items.setTextElideMode(Qt.TextElideMode.ElideNone)
        self.items.itemChanged.connect(self._update_label)
        layout.addWidget(self.items)
        self._update_label()

    def add_choice(self, text: str, key: str, tooltip: str = "") -> None:
        item = QListWidgetItem(text)
        item.setData(Qt.ItemDataRole.UserRole, key)
        item.setToolTip(tooltip or text)
        item.setFlags(item.flags() | Qt.ItemFlag.ItemIsUserCheckable)
        item.setCheckState(Qt.CheckState.Unchecked)
        self.items.addItem(item)
        self._filter()

    def checked_keys(self) -> list[str]:
        return [str(item.data(Qt.ItemDataRole.UserRole))
                for index in range(self.items.count())
                if (item := self.items.item(index)) is not None
                and item.checkState() == Qt.CheckState.Checked]

    def clear_checks(self) -> None:
        for index in range(self.items.count()):
            item = self.items.item(index)
            if item is not None:
                item.setCheckState(Qt.CheckState.Unchecked)
        self._update_label()

    def _update_label(self) -> None:
        count = len(self.checked_keys())
        selection = tr("已选") + f" {count} " + tr("项") if count else tr("全部")
        self._label.setText(f"{self._title} · {selection}")

    def _filter(self) -> None:
        query = self.search.text().strip().casefold()
        for index in range(self.items.count()):
            item = self.items.item(index)
            if item is not None:
                item.setHidden(query not in (item.text() + " " + item.toolTip()).casefold())


def _qdate(value: date) -> QDate:
    return QDate(value.year, value.month, value.day)


def _format_time(value: str) -> str:
    return value.replace("T", " ")[:23] if value else "—"


class DailyHistoryDialog(QDialog):
    """任务历史入口；批量记录可下钻到所属的单任务记录。"""

    _PAGE_SIZES = (50, 100, 200)
    _DEFAULT_PAGE_SIZE = 100
    _MIN_PAGE_SPIN_DIGITS = 4

    def __init__(self, parent=None,
                 repository: TaskHistoryRepository | None = None):
        super().__init__(parent)
        self.setWindowTitle(tr("任务历史"))
        # QDialog 默认只给关闭和「?」，没有最大化/最小化。这个窗口是长时间
        # 并排使用的非模态工具，必须允许放大。
        self.setWindowFlag(Qt.WindowType.WindowMinimizeButtonHint, True)
        self.setWindowFlag(Qt.WindowType.WindowMaximizeButtonHint, True)
        self.setWindowFlag(Qt.WindowType.WindowContextHelpButtonHint, False)
        self.resize(1220, 660)
        self._repository = repository
        self._task_records: list[TaskRunRecord] = []
        self._batch_records: list[BatchRunRecord] = []
        self._batch_filter = ""
        self._task_page = 1
        self._task_page_size = self._DEFAULT_PAGE_SIZE
        self._task_total = 0
        self._task_page_count = 1
        self._batch_page = 1
        self._batch_page_size = self._DEFAULT_PAGE_SIZE
        self._batch_total = 0
        self._batch_page_count = 1
        state = load_ui_page_state("task_history")
        self._build_ui()
        self._restore_ui_state(state)
        self.refresh_options()

    def _restore_ui_state(self, state: dict) -> None:
        size = state.get("window_size")
        width, height = (size if self._valid_sizes(size)
                         else (self.width(), self.height()))
        # 上次可能是在更大的显示器（或最大化状态）下保存的尺寸。按当前
        # 显示器可用区域收敛并居中，避免在副屏上开出一个比屏幕还大的窗口。
        available = self._target_screen().availableGeometry()
        width = max(720, min(width, available.width()))
        height = max(480, min(height, available.height()))
        self.resize(width, height)
        self.move(
            available.x() + max(0, (available.width() - width) // 2),
            available.y() + max(0, (available.height() - height) // 2),
        )
        if state.get("window_maximized") is True:
            self.setWindowState(
                self.windowState() | Qt.WindowState.WindowMaximized)
        for key, splitter in (("task_splitter_sizes", self._task_splitter),
                              ("batch_splitter_sizes", self._batch_splitter)):
            sizes = state.get(key)
            if self._valid_sizes(sizes):
                splitter.setSizes(sizes)
        task_ps = state.get("task_page_size")
        if task_ps in self._PAGE_SIZES:
            self._task_page_size = int(task_ps)
            self._sync_combo_value(self._task_page_size_combo, self._task_page_size)
        batch_ps = state.get("batch_page_size")
        if batch_ps in self._PAGE_SIZES:
            self._batch_page_size = int(batch_ps)
            self._sync_combo_value(self._batch_page_size_combo, self._batch_page_size)

    @staticmethod
    def _sync_combo_value(combo: QComboBox, value: int) -> None:
        idx = combo.findData(value)
        if idx < 0:
            return
        combo.blockSignals(True)
        try:
            combo.setCurrentIndex(idx)
        finally:
            combo.blockSignals(False)

    def _target_screen(self):
        """窗口将出现在哪块屏幕上：跟随父窗口，独立打开时用主屏。"""
        parent = self.parentWidget()
        return parent.screen() if parent is not None else self.screen()

    @staticmethod
    def _valid_sizes(value: object) -> TypeGuard[list[int]]:
        return (isinstance(value, list) and len(value) == 2
                and all(type(size) is int and size > 0 for size in value))

    def done(self, result: int) -> None:
        # QDialog 的窗口关闭、Esc 和 accept/reject 都经由 done 收尾。
        try:
            normal = self.normalGeometry()
            size = ([normal.width(), normal.height()]
                    if self.isMaximized() and normal.width() > 0
                    else [self.width(), self.height()])
            update_ui_page_state("task_history", {
                "window_size": size,
                "window_maximized": self.isMaximized(),
                "task_splitter_sizes": self._task_splitter.sizes(),
                "batch_splitter_sizes": self._batch_splitter.sizes(),
                "task_page_size": self._task_page_size,
                "batch_page_size": self._batch_page_size,
            })
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"保存任务历史窗口状态失败: {exc}")
        super().done(result)

    def _build_ui(self) -> None:
        layout = QVBoxLayout(self)
        self._tabs = QTabWidget()
        self._tabs.addTab(self._build_task_page(), tr("任务历史"))
        self._tabs.addTab(self._build_batch_page(), tr("批量历史"))
        layout.addWidget(self._tabs)

    def _build_task_page(self) -> QWidget:
        page = QWidget()
        layout = QHBoxLayout(page)
        split = QSplitter(Qt.Orientation.Horizontal)
        split.setChildrenCollapsible(False)
        layout.addWidget(split)
        left = QWidget()
        left_layout = QVBoxLayout(left)
        left_layout.setContentsMargins(0, 0, 0, 0)
        left_layout.addWidget(self._build_date_controls())
        self._task_filter_splitter = QSplitter(Qt.Orientation.Vertical)
        self._task_filter_splitter.setChildrenCollapsible(False)
        choices = QWidget()
        choices_layout = QHBoxLayout(choices)
        choices_layout.setContentsMargins(0, 0, 0, 0)
        self._users = _HistoryChoices(tr("用户"))
        self._tasks = _HistoryChoices(tr("任务"))
        choices_layout.addWidget(self._users, 1)
        choices_layout.addWidget(self._tasks, 1)
        self._task_filter_splitter.addWidget(choices)
        results = QWidget()
        results_layout = QVBoxLayout(results)
        results_layout.setContentsMargins(0, 0, 0, 0)
        batch_filter_row = QHBoxLayout()
        self._batch_filter_label = QLabel()
        self._batch_filter_label.setWordWrap(True)
        self._batch_filter_label.setVisible(False)
        batch_filter_row.addWidget(self._batch_filter_label, 1)
        self._clear_batch_filter_button = QPushButton(tr("返回全部任务"))
        self._clear_batch_filter_button.clicked.connect(self._clear_batch_filter)
        self._clear_batch_filter_button.setVisible(False)
        batch_filter_row.addWidget(self._clear_batch_filter_button)
        results_layout.addLayout(batch_filter_row)
        self._task_table = QTableWidget(0, 5)
        self._task_table.setHorizontalHeaderLabels([
            tr("开始时间"), tr("用户"), tr("任务"), tr("状态"), tr("耗时"),
        ])
        self._configure_table(self._task_table)
        self._task_table.itemSelectionChanged.connect(self._show_selected_task)
        self._task_table.cellDoubleClicked.connect(
            lambda _row, _column: self._open_task_result())
        results_layout.addWidget(self._task_table, 1)
        (
            task_pager,
            self._task_summary_label,
            self._task_page_size_combo,
            self._task_page_label,
            self._task_page_spin,
            self._task_jump_button,
            self._task_first_button,
            self._task_prev_button,
            self._task_next_button,
            self._task_last_button,
        ) = self._build_pager(
            current_size=self._task_page_size,
            on_size_changed=self._on_task_page_size_changed,
            on_first=lambda: self._go_to_task_page(1),
            on_prev=lambda: self._go_to_task_page(self._task_page - 1),
            on_jump=self._jump_to_task_page,
            on_next=lambda: self._go_to_task_page(self._task_page + 1),
            on_last=lambda: self._go_to_task_page(self._task_page_count),
        )
        results_layout.addLayout(task_pager)
        self._task_filter_splitter.addWidget(results)
        self._task_filter_splitter.setStretchFactor(0, 0)
        self._task_filter_splitter.setStretchFactor(1, 1)
        self._task_filter_splitter.setSizes([170, 350])
        left_layout.addWidget(self._task_filter_splitter, 1)
        self._task_viewer = HistoryViewer()
        split.addWidget(left)
        split.addWidget(self._task_viewer)
        split.setSizes([540, 650])
        self._task_splitter = split
        apply_button_style(self._clear_batch_filter_button, variant="neutral")
        return page

    def _build_batch_page(self) -> QWidget:
        page = QWidget()
        layout = QHBoxLayout(page)
        split = QSplitter(Qt.Orientation.Horizontal)
        split.setChildrenCollapsible(False)
        layout.addWidget(split)
        left = QWidget()
        left_layout = QVBoxLayout(left)
        left_layout.setContentsMargins(0, 0, 0, 0)
        dates = QHBoxLayout()
        dates.addWidget(QLabel(tr("开始日期")))
        self._batch_start_date = QDateEdit()
        self._batch_start_date.setCalendarPopup(True)
        self._batch_start_date.setDisplayFormat("yyyy-MM-dd")
        dates.addWidget(self._batch_start_date)
        dates.addWidget(QLabel(tr("结束日期")))
        self._batch_end_date = QDateEdit()
        self._batch_end_date.setCalendarPopup(True)
        self._batch_end_date.setDisplayFormat("yyyy-MM-dd")
        dates.addWidget(self._batch_end_date)
        dates.addStretch(1)
        left_layout.addLayout(dates)
        controls = QHBoxLayout()
        controls.addWidget(QLabel(tr("执行目标")))
        self._batch_target_kind = self._build_target_kind_combo()
        controls.addWidget(self._batch_target_kind)
        controls.addWidget(QLabel(tr("状态")))
        self._batch_status = self._build_status_combo()
        controls.addWidget(self._batch_status)
        controls.addStretch(1)
        self._batch_query_button = QPushButton(tr("查询"))
        self._batch_query_button.clicked.connect(lambda: self.refresh_batches(reset_page=True))
        controls.addWidget(self._batch_query_button)
        left_layout.addLayout(controls)
        self._batch_table = QTableWidget(0, 5)
        self._batch_table.setHorizontalHeaderLabels([
            tr("开始时间"), tr("配置"), tr("状态"), tr("耗时"), tr("任务数"),
        ])
        self._configure_table(self._batch_table)
        self._batch_table.itemSelectionChanged.connect(self._show_selected_batch)
        self._batch_table.cellDoubleClicked.connect(
            lambda _row, _column: self._view_batch_tasks())
        left_layout.addWidget(self._batch_table, 1)
        (
            batch_pager,
            self._batch_summary_label,
            self._batch_page_size_combo,
            self._batch_page_label,
            self._batch_page_spin,
            self._batch_jump_button,
            self._batch_first_button,
            self._batch_prev_button,
            self._batch_next_button,
            self._batch_last_button,
        ) = self._build_pager(
            current_size=self._batch_page_size,
            on_size_changed=self._on_batch_page_size_changed,
            on_first=lambda: self._go_to_batch_page(1),
            on_prev=lambda: self._go_to_batch_page(self._batch_page - 1),
            on_jump=self._jump_to_batch_page,
            on_next=lambda: self._go_to_batch_page(self._batch_page + 1),
            on_last=lambda: self._go_to_batch_page(self._batch_page_count),
        )
        left_layout.addLayout(batch_pager)
        self._view_batch_tasks_button = QPushButton(tr("查看全部单任务"))
        self._view_batch_tasks_button.clicked.connect(self._view_batch_tasks)
        self._view_batch_tasks_button.setEnabled(False)
        left_layout.addWidget(self._view_batch_tasks_button)
        self._batch_viewer = HistoryViewer(batch=True)
        split.addWidget(left)
        split.addWidget(self._batch_viewer)
        split.setSizes([540, 650])
        self._batch_splitter = split
        apply_button_style(self._batch_query_button, self._view_batch_tasks_button, variant="action")
        return page

    def _build_date_controls(self) -> QWidget:
        widget = QWidget()
        layout = QVBoxLayout(widget)
        layout.setContentsMargins(0, 0, 0, 0)
        dates = QHBoxLayout()
        dates.addWidget(QLabel(tr("开始日期")))
        self._start_date = QDateEdit()
        self._start_date.setCalendarPopup(True)
        self._start_date.setDisplayFormat("yyyy-MM-dd")
        dates.addWidget(self._start_date)
        dates.addWidget(QLabel(tr("结束日期")))
        self._end_date = QDateEdit()
        self._end_date.setCalendarPopup(True)
        self._end_date.setDisplayFormat("yyyy-MM-dd")
        dates.addWidget(self._end_date)
        dates.addStretch(1)
        layout.addLayout(dates)
        controls = QHBoxLayout()
        controls.addWidget(QLabel(tr("执行目标")))
        self._task_target_kind = self._build_target_kind_combo()
        controls.addWidget(self._task_target_kind)
        controls.addWidget(QLabel(tr("状态")))
        self._task_status = self._build_status_combo()
        controls.addWidget(self._task_status)
        controls.addStretch(1)
        self._query_button = QPushButton(tr("查询"))
        self._query_button.clicked.connect(lambda: self.refresh_tasks(reset_page=True))
        controls.addWidget(self._query_button)
        layout.addLayout(controls)
        apply_button_style(self._query_button, variant="action")
        return widget

    @staticmethod
    def _build_target_kind_combo() -> QComboBox:
        combo = AutoWidthComboBox(width_mode=ComboWidthMode.FULL)
        combo.addItem(tr("全部"), None)
        combo.addItem(tr("窗口"), "windows")
        combo.addItem(tr("设备"), "adb")
        combo.addItem(tr("未记录"), "")
        return combo

    @staticmethod
    def _build_status_combo() -> AutoWidthComboBox:
        combo = AutoWidthComboBox(width_mode=ComboWidthMode.FULL)
        combo.addItem(tr("全部"), None)
        for key, label in _STATUS_LABELS.items():
            combo.addItem(label, key)
        return combo

    @staticmethod
    def _configure_table(table: QTableWidget) -> None:
        table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        table.setAlternatingRowColors(True)
        vertical_header = table.verticalHeader()
        horizontal_header = table.horizontalHeader()
        assert vertical_header is not None
        assert horizontal_header is not None
        vertical_header.setVisible(False)
        horizontal_header.setStretchLastSection(False)

    def _repo(self) -> TaskHistoryRepository:
        if self._repository is None:
            self._repository = TaskHistoryRepository()
        return self._repository

    def refresh_options(self) -> None:
        try:
            users, tasks = self._repo().filter_options()
            earliest, latest = self._repo().date_bounds()
        except Exception as exc:  # noqa: BLE001
            self._show_read_error(exc)
            return
        self._users.items.clear()
        for username in users:
            self._users.add_choice(username or tr("未记录用户"), username)
        self._users.clear_checks()
        self._tasks.items.clear()
        name_counts = Counter(name for _, name in tasks)
        for task_id, task_name in tasks:
            name = task_name or task_id
            text = f"{name} ({task_id})" if name_counts[task_name] > 1 else name
            self._tasks.add_choice(text, task_id, f"{name} ({task_id})")
        self._tasks.clear_checks()
        for start_widget in (self._start_date, self._batch_start_date):
            start_widget.setDate(_qdate(earliest))
        for end_widget in (self._end_date, self._batch_end_date):
            end_widget.setDate(_qdate(latest))
        self.refresh_tasks()
        self.refresh_batches()

    def _build_pager(
        self,
        *,
        current_size: int,
        on_size_changed,
        on_first,
        on_prev,
        on_jump,
        on_next,
        on_last,
    ) -> tuple[
        QVBoxLayout,
        QLabel,
        AutoWidthComboBox,
        QLabel,
        QSpinBox,
        QPushButton,
        QPushButton,
        QPushButton,
        QPushButton,
        QPushButton,
    ]:
        box = QVBoxLayout()
        box.setContentsMargins(0, 2, 0, 0)
        box.setSpacing(4)

        info_row = QHBoxLayout()
        info_row.setSpacing(6)
        summary_label = QLabel()
        set_status_tone(summary_label, "", "muted")
        info_row.addWidget(summary_label)
        page_label = QLabel()
        set_status_tone(page_label, "", "muted")
        info_row.addWidget(page_label)
        info_row.addStretch(1)
        info_row.addWidget(QLabel(tr("每页")))
        size_combo = AutoWidthComboBox(self, width_mode=ComboWidthMode.FULL)
        for size in self._PAGE_SIZES:
            size_combo.addItem(str(size), size)
        self._sync_combo_value(size_combo, current_size)
        size_combo.currentIndexChanged.connect(on_size_changed)
        info_row.addWidget(size_combo)
        info_row.addWidget(QLabel(tr("条")))
        box.addLayout(info_row)

        nav_row = QHBoxLayout()
        nav_row.setSpacing(6)
        nav_row.addStretch(1)
        btn_first = QPushButton(tr("首页"), self)
        btn_prev = QPushButton(tr("上一页"), self)
        btn_next = QPushButton(tr("下一页"), self)
        btn_last = QPushButton(tr("末页"), self)
        btn_first.clicked.connect(on_first)
        btn_prev.clicked.connect(on_prev)
        btn_next.clicked.connect(on_next)
        btn_last.clicked.connect(on_last)
        for btn in (btn_first, btn_prev, btn_next, btn_last):
            apply_compact_button_style(btn, variant="neutral")
        fit_button_width(btn_first, btn_prev, btn_next, btn_last)

        spin_page = QSpinBox(self)
        spin_page.setRange(1, 1)
        spin_page.setKeyboardTracking(False)
        spin_page.setAlignment(Qt.AlignmentFlag.AlignCenter)
        spin_page.setFixedWidth(
            self.fontMetrics().horizontalAdvance("0" * self._MIN_PAGE_SPIN_DIGITS) + 32
        )
        spin_page.editingFinished.connect(on_jump)

        btn_jump = QPushButton(tr("跳至"), self)
        btn_jump.clicked.connect(on_jump)
        apply_compact_button_style(btn_jump, variant="action")

        nav_row.addWidget(btn_first)
        nav_row.addWidget(btn_prev)
        nav_row.addWidget(spin_page)
        nav_row.addWidget(btn_jump)
        nav_row.addWidget(btn_next)
        nav_row.addWidget(btn_last)
        box.addLayout(nav_row)

        return (
            box,
            summary_label,
            size_combo,
            page_label,
            spin_page,
            btn_jump,
            btn_first,
            btn_prev,
            btn_next,
            btn_last,
        )

    def _update_pager_controls(
        self,
        *,
        total: int,
        shown: int,
        page: int,
        page_size: int,
        page_count: int,
        summary_label: QLabel,
        page_label: QLabel,
        spin_page: QSpinBox,
        btn_jump: QPushButton,
        btn_first: QPushButton,
        btn_prev: QPushButton,
        btn_next: QPushButton,
        btn_last: QPushButton,
    ) -> None:
        start = (page - 1) * page_size + 1 if total and shown else 0
        end = start + shown - 1 if shown else 0
        summary_label.setText(tr("共 {total} 条").format(total=f"{total:,}"))
        page_label.setText(
            tr("第 {page} / {pages} 页 · {start}–{end} 条").format(
                page=page, pages=page_count, start=start, end=end,
            )
        )
        spin_page.blockSignals(True)
        try:
            spin_page.setRange(1, page_count)
            spin_page.setValue(page)
        finally:
            spin_page.blockSignals(False)
        digits = max(self._MIN_PAGE_SPIN_DIGITS, len(str(page_count)))
        spin_page.setFixedWidth(
            self.fontMetrics().horizontalAdvance("0" * digits) + 32
        )
        btn_first.setEnabled(page > 1)
        btn_prev.setEnabled(page > 1)
        btn_next.setEnabled(page < page_count)
        btn_last.setEnabled(page < page_count)
        spin_page.setEnabled(page_count > 1)
        btn_jump.setEnabled(page_count > 1)

    def _go_to_task_page(self, page: int) -> None:
        target = min(max(1, int(page)), self._task_page_count)
        if target == self._task_page:
            return
        self._task_page = target
        self.refresh_tasks(reset_page=False)

    def _jump_to_task_page(self) -> None:
        self._go_to_task_page(self._task_page_spin.value())

    def _on_task_page_size_changed(self) -> None:
        data = self._task_page_size_combo.currentData()
        if data is None:
            return
        new_size = int(data)
        if new_size == self._task_page_size:
            return
        self._task_page_size = new_size
        self.refresh_tasks(reset_page=True)

    def _go_to_batch_page(self, page: int) -> None:
        target = min(max(1, int(page)), self._batch_page_count)
        if target == self._batch_page:
            return
        self._batch_page = target
        self.refresh_batches(reset_page=False)

    def _jump_to_batch_page(self) -> None:
        self._go_to_batch_page(self._batch_page_spin.value())

    def _on_batch_page_size_changed(self) -> None:
        data = self._batch_page_size_combo.currentData()
        if data is None:
            return
        new_size = int(data)
        if new_size == self._batch_page_size:
            return
        self._batch_page_size = new_size
        self.refresh_batches(reset_page=True)

    def refresh_tasks(self, *, reset_page: bool = True) -> None:
        start = self._start_date.date().toPyDate()
        end = self._end_date.date().toPyDate()
        if not self._valid_dates(start, end):
            return
        if reset_page:
            self._task_page = 1
        query_kwargs = {
            "usernames": self._users.checked_keys(),
            "task_ids": self._tasks.checked_keys(),
            "status": self._task_status.currentData(),
            "batch_run_id": self._batch_filter or None,
            "target_kind": self._task_target_kind.currentData(),
            "start_date": start,
            "end_date": end,
        }
        try:
            self._task_total = self._repo().count_task_runs(**query_kwargs)
            self._task_page_count = max(
                1,
                (self._task_total + self._task_page_size - 1) // self._task_page_size,
            )
            self._task_page = min(max(1, self._task_page), self._task_page_count)
            offset = (self._task_page - 1) * self._task_page_size
            self._task_records = self._repo().list_task_runs(
                **query_kwargs,
                limit=self._task_page_size,
                offset=offset,
            )
        except Exception as exc:  # noqa: BLE001
            self._show_read_error(exc)
            return
        self._task_table.setUpdatesEnabled(False)
        self._task_table.blockSignals(True)
        try:
            self._task_table.setRowCount(len(self._task_records))
            for row, record in enumerate(self._task_records):
                dur_text, dur_tooltip = self._format_duration_cell(record)
                values = (
                    _format_time(record.started_at), record.username or tr("未记录用户"),
                    record.task_name, _STATUS_LABELS.get(record.status, record.status),
                    dur_text,
                )
                for column, value in enumerate(values):
                    item = QTableWidgetItem(value)
                    item.setToolTip(dur_tooltip if column == 4 else value)
                    self._task_table.setItem(row, column, item)
            self._task_table.resizeColumnsToContents()
            header = self._task_table.horizontalHeader()
            assert header is not None
            header.setSectionResizeMode(2, QHeaderView.ResizeMode.Stretch)
        finally:
            self._task_table.blockSignals(False)
            self._task_table.setUpdatesEnabled(True)
        self._update_pager_controls(
            total=self._task_total,
            shown=len(self._task_records),
            page=self._task_page,
            page_size=self._task_page_size,
            page_count=self._task_page_count,
            summary_label=self._task_summary_label,
            page_label=self._task_page_label,
            spin_page=self._task_page_spin,
            btn_jump=self._task_jump_button,
            btn_first=self._task_first_button,
            btn_prev=self._task_prev_button,
            btn_next=self._task_next_button,
            btn_last=self._task_last_button,
        )
        if self._task_records:
            self._task_table.selectRow(0)
            self._show_selected_task()
        else:
            self._task_viewer.clear()

    def refresh_batches(self, *, reset_page: bool = True) -> None:
        start = self._batch_start_date.date().toPyDate()
        end = self._batch_end_date.date().toPyDate()
        if not self._valid_dates(start, end):
            return
        if reset_page:
            self._batch_page = 1
        query_kwargs = {
            "start_date": start,
            "end_date": end,
            "target_kind": self._batch_target_kind.currentData(),
            "status": self._batch_status.currentData(),
        }
        try:
            self._batch_total = self._repo().count_batch_runs(**query_kwargs)
            self._batch_page_count = max(
                1,
                (self._batch_total + self._batch_page_size - 1) // self._batch_page_size,
            )
            self._batch_page = min(max(1, self._batch_page), self._batch_page_count)
            offset = (self._batch_page - 1) * self._batch_page_size
            self._batch_records = self._repo().list_batch_runs(
                **query_kwargs,
                limit=self._batch_page_size,
                offset=offset,
            )
        except Exception as exc:  # noqa: BLE001
            self._show_read_error(exc)
            return
        self._batch_table.setUpdatesEnabled(False)
        self._batch_table.blockSignals(True)
        try:
            self._batch_table.setRowCount(len(self._batch_records))
            for row, record in enumerate(self._batch_records):
                dur_text, dur_tooltip = self._format_duration_cell(record)
                values = (
                    _format_time(record.started_at), record.config_name,
                    _STATUS_LABELS.get(record.status, record.status),
                    dur_text,
                    str(record.task_count),
                )
                for column, value in enumerate(values):
                    item = QTableWidgetItem(value)
                    item.setToolTip(dur_tooltip if column == 3 else value)
                    self._batch_table.setItem(row, column, item)
            self._batch_table.resizeColumnsToContents()
            header = self._batch_table.horizontalHeader()
            assert header is not None
            header.setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        finally:
            self._batch_table.blockSignals(False)
            self._batch_table.setUpdatesEnabled(True)
        self._update_pager_controls(
            total=self._batch_total,
            shown=len(self._batch_records),
            page=self._batch_page,
            page_size=self._batch_page_size,
            page_count=self._batch_page_count,
            summary_label=self._batch_summary_label,
            page_label=self._batch_page_label,
            spin_page=self._batch_page_spin,
            btn_jump=self._batch_jump_button,
            btn_first=self._batch_first_button,
            btn_prev=self._batch_prev_button,
            btn_next=self._batch_next_button,
            btn_last=self._batch_last_button,
        )
        if self._batch_records:
            self._batch_table.selectRow(0)
            self._show_selected_batch()
        else:
            self._batch_viewer.clear()
            self._view_batch_tasks_button.setEnabled(False)

    def _selected_task(self) -> TaskRunRecord | None:
        row = self._task_table.currentRow()
        return self._task_records[row] if 0 <= row < len(self._task_records) else None

    def _selected_batch(self) -> BatchRunRecord | None:
        row = self._batch_table.currentRow()
        return self._batch_records[row] if 0 <= row < len(self._batch_records) else None

    def _show_selected_task(self) -> None:
        record = self._selected_task()
        if record is None:
            self._task_viewer.clear()
            return
        self._task_viewer.set_record(
            log=resolve_history_path(record.log_path),
            content=resolve_history_path(record.result_path),
            details=self._detail_text(record, {
                "用户": record.username,
                "任务": record.task_name,
                "性质": _SCOPE_LABELS.get(record.task_scope, record.task_scope),
                "方式": _SOURCE_LABELS.get(record.source, record.source),
                "输入参数": record.params,
                "执行结果": str(resolve_history_path(record.result_path) or ""),
                "执行日志": str(resolve_history_path(record.log_path) or ""),
                "错误": record.error_message,
                "任务记录 ID": record.task_run_id,
                "批量记录 ID": record.batch_run_id,
            }))

    def _show_selected_batch(self) -> None:
        record = self._selected_batch()
        self._view_batch_tasks_button.setEnabled(record is not None)
        if record is None:
            self._batch_viewer.clear()
            return
        self._batch_viewer.set_record(
            content=resolve_history_path(record.report_path),
            details=self._detail_text(record, {
                "配置": record.config_name,
                "任务数": record.task_count,
                "批量输入快照": record.input_snapshot,
                "批量报告": str(resolve_history_path(record.report_path) or ""),
                "错误": record.error_message,
                "批量记录 ID": record.batch_run_id,
            }))

    @staticmethod
    def _detail_text(record: TaskRunRecord | BatchRunRecord, fields: dict) -> str:
        lines = [
            tr("状态") + f"：{_STATUS_LABELS.get(record.status, record.status)}",
        ]
        finished = bool(record.finished_at)
        active_ms = getattr(record, "active_duration_ms", None)
        if finished and active_ms is not None and (record.duration_ms - active_ms) >= 1000:
            paused_ms = record.duration_ms - active_ms
            lines.append(tr("实际耗时") + f"：{active_ms / 1000:.1f} s")
            lines.append(tr("总耗时") + f"：{record.duration_ms / 1000:.1f} s")
            lines.append(tr("暂停时长") + f"：{paused_ms / 1000:.1f} s")
        else:
            lines.append(
                tr("耗时") + f"：{DailyHistoryDialog._duration(record.duration_ms, finished)}",
            )
        lines.extend([
            tr("执行目标") + f"：{record.target_label or record.target_id or '—'}",
            tr("开始时间") + f"：{_format_time(record.started_at)}",
            tr("结束时间") + f"：{_format_time(record.finished_at)}",
        ])
        for label, value in fields.items():
            if not value:
                continue
            if isinstance(value, (dict, list)):
                value = "\n" + json.dumps(value, ensure_ascii=False, indent=2, default=str)
            lines.append(f"{tr(label)}：{value}")
        return "\n\n".join(lines)

    def _view_batch_tasks(self) -> None:
        record = self._selected_batch()
        if record is None:
            return
        self._batch_filter = record.batch_run_id
        self._batch_filter_label.setText(
            tr_label('当前批次') + record.config_name + " · " + _format_time(record.started_at))
        self._batch_filter_label.setVisible(True)
        self._clear_batch_filter_button.setVisible(True)
        self._users.clear_checks()
        self._tasks.clear_checks()
        self._users.search.clear()
        self._tasks.search.clear()
        self._task_status.setCurrentIndex(0)
        self._task_target_kind.setCurrentIndex(0)
        # 从批次本身及其子任务取日期，覆盖跨午夜和未收尾的批次。
        try:
            tasks = self._repo().list_task_runs(batch_run_id=record.batch_run_id)
        except Exception as exc:  # noqa: BLE001
            self._show_read_error(exc)
            return
        dates = [datetime.fromisoformat(value).date()
                 for value in (record.started_at, record.finished_at,
                               *(task.started_at for task in tasks)) if value]
        self._start_date.setDate(_qdate(min(dates)))
        self._end_date.setDate(_qdate(max(dates)))
        self.refresh_tasks()
        self._tabs.setCurrentIndex(0)

    def _clear_batch_filter(self) -> None:
        self._batch_filter = ""
        self._batch_filter_label.setVisible(False)
        self._clear_batch_filter_button.setVisible(False)
        self.refresh_tasks()

    def _open_task_result(self) -> None:
        self._task_viewer.show_content()

    def focus_task_run(self, task_run_id: str) -> bool:
        """定位到指定任务记录并展示其执行日志；筛选条件与日期窗口为定位让路。"""
        task_run_id = str(task_run_id or "").strip()
        if not task_run_id:
            return False
        try:
            record = self._repo().get_task_run(task_run_id)
        except Exception as exc:  # noqa: BLE001
            self._show_read_error(exc)
            return False
        if record is None:
            return False
        self._batch_filter = ""
        self._batch_filter_label.setVisible(False)
        self._clear_batch_filter_button.setVisible(False)
        self._users.clear_checks()
        self._tasks.clear_checks()
        self._task_status.setCurrentIndex(0)
        self._task_target_kind.setCurrentIndex(0)
        try:
            day = datetime.fromisoformat(record.started_at).date()
        except (TypeError, ValueError):
            day = None
        if day is not None:
            # 记录可能落在上一次查看的日期窗口之外（比如停在更早的一天）。
            self._start_date.setDate(
                _qdate(min(day, self._start_date.date().toPyDate())))
            self._end_date.setDate(
                _qdate(max(day, self._end_date.date().toPyDate())))
        start = self._start_date.date().toPyDate()
        end = self._end_date.date().toPyDate()
        try:
            offset = self._repo().task_run_offset(
                task_run_id, start_date=start, end_date=end,
            )
        except Exception as exc:  # noqa: BLE001
            self._show_read_error(exc)
            return False
        if offset is None:
            return False
        self._task_page = offset // self._task_page_size + 1
        self.refresh_tasks(reset_page=False)
        for row, task in enumerate(self._task_records):
            if task.task_run_id != task_run_id:
                continue
            self._tabs.setCurrentIndex(0)
            self._task_table.selectRow(row)
            self._task_table.scrollToItem(
                self._task_table.item(row, 0),
                QAbstractItemView.ScrollHint.PositionAtCenter)
            self._task_viewer.tabs.setCurrentIndex(0)
            return True
        return False

    def _valid_dates(self, start: date, end: date) -> bool:
        if start <= end:
            return True
        QMessageBox.information(
            self, tr("日期范围无效"), tr("开始日期不能晚于结束日期"))
        return False

    @staticmethod
    def _duration(duration_ms: int, finished: bool) -> str:
        return f"{duration_ms / 1000:.1f} s" if finished else "—"

    @staticmethod
    def _format_duration_cell(record: TaskRunRecord | BatchRunRecord) -> tuple[str, str]:
        """返回历史表格「耗时」列的展示文本与悬停拆分说明。"""
        if not record.finished_at:
            return "—", "—"
        active_ms = getattr(record, "active_duration_ms", None)
        if active_ms is not None and (record.duration_ms - active_ms) >= 1000:
            paused_ms = record.duration_ms - active_ms
            cell = tr("{active}（总 {total}）").format(
                active=f"{active_ms / 1000:.1f} s",
                total=f"{record.duration_ms / 1000:.1f} s",
            )
            tooltip = (
                f"{tr('实际耗时')}：{active_ms / 1000:.1f} s\n"
                f"{tr('总耗时')}：{record.duration_ms / 1000:.1f} s\n"
                f"{tr('暂停时长')}：{paused_ms / 1000:.1f} s"
            )
            return cell, tooltip
        text = f"{record.duration_ms / 1000:.1f} s"
        return text, text

    def _show_read_error(self, exc: Exception) -> None:
        logger.warning(f"任务历史读取失败: {exc}")
        QMessageBox.warning(self, tr("任务历史暂不可用"), str(exc))
