"""插件管理对话框的「第三方插件」页签（基于任意 Git 仓库）。"""
from __future__ import annotations

import threading
from typing import Callable

from loguru import logger
from PyQt6 import sip
from PyQt6.QtCore import QTimer, pyqtSignal
from PyQt6.QtGui import QResizeEvent, QShowEvent
from PyQt6.QtWidgets import (
    QAbstractItemView,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from ..core.config import load_disabled_plugins
from ..i18n import tr
from ..runtime.plugins import builtin_app_ids
from ..runtime.plugins.contracts import InstalledPluginInfo
from ..runtime.plugins.deps import redact_url_credentials, sanitize_url_for_log
from ..runtime.plugins.git_source import (
    GitDiscoveredPlugin,
    GitSourceRecord,
    add_or_refresh_git_source,
    check_git_source_update,
    install_plugin_from_git_source,
    is_git_available,
    is_git_plugin_update_available,
    is_running_as_admin,
    list_git_remote_branches,
    list_git_sources,
    make_repo_id,
    normalize_git_source,
    remove_git_source,
    supports_https_fallback,
    switch_git_source_ref,
)
from ..runtime.plugins.store import get_managed_record, uninstall_managed_plugin
from .widgets.button_styles import apply_button_style, exec_styled_message_box
from .widgets.combo_box import AutoWidthComboBox, ComboWidthMode
from .widgets.table_layout import (
    ColumnSpec,
    configure_balanced_table_header,
    distribute_table_columns,
)

_SOURCES_TABLE_COLUMNS: tuple[ColumnSpec, ...] = (
    ColumnSpec(weight=2.8, min_width=200, max_natural=360, padding=24),
    ColumnSpec(weight=0.85, min_width=96, max_natural=180, padding=22),
    ColumnSpec(weight=0.9, min_width=92, max_natural=180, padding=22),
    ColumnSpec(weight=1.6, min_width=120, max_natural=240, padding=22),
    ColumnSpec(weight=0.0, min_width=116, padding=14),
)

_PLUGINS_TABLE_COLUMNS: tuple[ColumnSpec, ...] = (
    ColumnSpec(weight=2.2, min_width=150, max_natural=280, padding=24),
    ColumnSpec(weight=1.0, min_width=96, max_natural=180, padding=22),
    ColumnSpec(weight=1.3, min_width=110, max_natural=220, padding=22),
    ColumnSpec(weight=0.9, min_width=100, max_natural=170, padding=22),
    ColumnSpec(weight=1.4, min_width=110, max_natural=220, padding=22),
    ColumnSpec(weight=0.0, min_width=100, padding=14),
)


def _short_repo_label(url: str, ref: str) -> str:
    text = url.rstrip("/")
    if text.endswith(".git"):
        text = text[:-4]
    tail = text.rsplit("/", 1)[-1]
    if ":" in tail:
        tail = tail.rsplit(":", 1)[-1]
    return f"{tail}@{ref}" if ref else tail


class _BranchComboBox(AutoWidthComboBox):
    """已添加仓库的分支选择框：首次展开时异步读取远端分支。"""

    branches_requested = pyqtSignal()

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(
            parent,
            width_mode=ComboWidthMode.POPUP,
            minimum_width=72,
        )
        self._branches_loaded = False
        self._pending_popup = False
        self._last_error = ""

    def setup_items(self, current_ref: str) -> None:
        self.blockSignals(True)
        self.clear()
        self.addItem(tr("默认分支"), "")
        if current_ref:
            self.addItem(current_ref, current_ref)
        index = self.findData(current_ref)
        self.setCurrentIndex(index if index >= 0 else 0)
        self.blockSignals(False)
        self.setToolTip(current_ref or tr("默认分支"))

    def set_branches(self, branches: tuple[str, ...] | list[str], *, error: str = "") -> None:
        old_data = self.currentData()
        self.blockSignals(True)
        self.clear()
        self.addItem(tr("默认分支"), "")
        for branch in branches:
            name = str(branch or "").strip()
            if name:
                self.addItem(name, name)
        if old_data and self.findData(old_data) < 0:
            self.addItem(str(old_data), old_data)
        target = "" if old_data is None else str(old_data)
        index = self.findData(target)
        self.setCurrentIndex(index if index >= 0 else 0)
        self.blockSignals(False)
        self._branches_loaded = True
        self._last_error = error
        self.setToolTip(error or (target or tr("默认分支")))
        if self._pending_popup:
            self._pending_popup = False
            if not error:
                QTimer.singleShot(0, self.showPopup)

    def set_current_ref(self, ref: str) -> None:
        index = self.findData(ref)
        self.blockSignals(True)
        self.setCurrentIndex(index if index >= 0 else 0)
        self.blockSignals(False)

    def showPopup(self) -> None:  # noqa: N802 - Qt API
        if not self._branches_loaded:
            self._pending_popup = True
            self.branches_requested.emit()
            return
        if self._last_error:
            self.branches_requested.emit()
        super().showPopup()


class ThirdPartyPluginsTab(QWidget):
    """从任意 Git 仓库拉取、扫描、安装、更新与卸载第三方插件的页签。"""

    plugin_installed = pyqtSignal(str, str, bool)
    plugin_uninstalled = pyqtSignal(str)

    _source_synced = pyqtSignal(object)
    _source_failed = pyqtSignal(str, str, str)
    _source_switched = pyqtSignal(str, object)
    _source_switch_failed = pyqtSignal(str, str)
    _branches_loaded = pyqtSignal(str, object, str)
    _updates_checked = pyqtSignal(int, int, str)
    _install_progress = pyqtSignal(str, str)
    _install_done = pyqtSignal(str, str, bool)
    _install_failed = pyqtSignal(str, str)

    def __init__(
        self,
        *,
        installed_lookup: Callable[[], dict[str, InstalledPluginInfo]],
        managed_enabled_lookup: Callable[[str], bool] | None = None,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._installed_lookup = installed_lookup
        self._managed_enabled_lookup = managed_enabled_lookup
        self._builtins = set(builtin_app_ids())
        self._git_available = is_git_available()
        self._is_admin = is_running_as_admin()
        self._sources: list[GitSourceRecord] = list(list_git_sources())
        self._busy_sources: set[str] = set()
        self._checking_source_ids: set[str] = set()
        self._syncing_ids: set[str] = set()
        self._switch_targets: dict[str, str] = {}
        self._busy_plugins: set[str] = set()
        self._busy_plugin_sources: dict[str, str] = {}
        self._checking_all = False
        self._modal_depth = 0
        self._refresh_deferred = False
        self._deferred_warnings: list[tuple[str, str]] = []
        self._branch_cache: dict[str, tuple[str, ...]] = {}
        self._branch_errors: dict[str, str] = {}
        self._branch_fetching: set[str] = set()
        self._branch_combos: dict[str, _BranchComboBox] = {}

        self._source_synced.connect(self._on_source_synced)
        self._source_failed.connect(self._on_source_failed)
        self._source_switched.connect(self._on_source_switched)
        self._source_switch_failed.connect(self._on_source_switch_failed)
        self._branches_loaded.connect(self._on_branches_loaded)
        self._updates_checked.connect(self._on_updates_checked)
        self._install_progress.connect(self._on_install_progress)
        self._install_done.connect(self._on_install_done)
        self._install_failed.connect(self._on_install_failed)

        self._setup_ui()
        self._apply_git_availability()
        self.refresh_tables()

    def _setup_ui(self) -> None:
        layout = QVBoxLayout(self)
        layout.setSpacing(8)

        # ── 安全提示条 ──
        if self._is_admin:
            risk_text = tr(
                "安全提醒：第三方 Git 插件会在进程内执行任意 Python 代码；"
                "当前律匠正以管理员权限运行，插件也将继承管理员权限，请仅安装信任仓库。"
            )
        else:
            risk_text = tr(
                "安全提醒：第三方 Git 插件未经官方审核，会在律匠进程内执行任意 Python 代码"
                "（若以管理员模式启动，插件也会获得管理员权限），请仅安装信任仓库。"
            )
        self._risk_banner = QLabel(risk_text, self)
        self._risk_banner.setWordWrap(True)
        self._risk_banner.setProperty("status", "warning")
        layout.addWidget(self._risk_banner)

        # ── Git 不可用提示 ──
        self._git_missing_label = QLabel(
            tr(
                "未检测到系统 Git：当前仅支持公开的 GitHub / GitLab / Gitee HTTPS 仓库；"
                "SSH、私有仓库或自建 Git 需先安装 Git 并加入 PATH，然后点击「重新检测」。"
            ),
            self,
        )
        self._git_missing_label.setWordWrap(True)
        self._git_missing_label.setProperty("status", "warning")
        layout.addWidget(self._git_missing_label)

        # ── 添加仓库输入栏 ──
        input_row = QHBoxLayout()
        input_row.setSpacing(6)

        self._url_input = QLineEdit(self)
        self._url_input.setPlaceholderText(
            tr("仓库地址（如 https://github.com/user/repo 或 git@github.com:user/repo.git）")
        )
        input_row.addWidget(self._url_input, 3)

        self._ref_input = QLineEdit(self)
        self._ref_input.setPlaceholderText(tr("分支/标签（可选，如 dev）"))
        input_row.addWidget(self._ref_input, 1)

        self._add_btn = QPushButton(tr("添加并扫描"), self)
        self._add_btn.clicked.connect(self._on_add_source)
        apply_button_style(self._add_btn, variant="action")
        input_row.addWidget(self._add_btn)

        self._check_all_btn = QPushButton(tr("检查更新"), self)
        self._check_all_btn.clicked.connect(self._on_check_all_updates)
        apply_button_style(self._check_all_btn, variant="neutral")
        input_row.addWidget(self._check_all_btn)

        self._recheck_git_btn = QPushButton(tr("重新检测"), self)
        self._recheck_git_btn.clicked.connect(self._on_recheck_git)
        apply_button_style(self._recheck_git_btn, variant="neutral")
        input_row.addWidget(self._recheck_git_btn)

        layout.addLayout(input_row)

        self._status_label = QLabel("", self)
        self._status_label.setWordWrap(True)
        layout.addWidget(self._status_label)

        # ── 上表：已添加 Git 源 ──
        sources_title = QLabel(tr("已添加仓库"), self)
        layout.addWidget(sources_title)

        self._sources_table = QTableWidget(0, 5, self)
        self._sources_table.setHorizontalHeaderLabels([
            tr("仓库地址"),
            tr("分支"),
            tr("提交"),
            tr("状态"),
            tr("操作"),
        ])
        self._sources_table.setSelectionMode(QAbstractItemView.SelectionMode.NoSelection)
        self._sources_table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self._sources_table.setMaximumHeight(135)
        svheader = self._sources_table.verticalHeader()
        if svheader is not None:
            svheader.setVisible(False)
        configure_balanced_table_header(self._sources_table)
        layout.addWidget(self._sources_table)

        # ── 下表：扫描出的插件 ──
        plugins_title = QLabel(tr("可安装与已管理插件"), self)
        layout.addWidget(plugins_title)

        self._plugins_table = QTableWidget(0, 6, self)
        self._plugins_table.setHorizontalHeaderLabels([
            tr("插件"),
            tr("ID"),
            tr("来源仓库"),
            tr("版本"),
            tr("本地状态"),
            tr("操作"),
        ])
        self._plugins_table.setSelectionMode(QAbstractItemView.SelectionMode.NoSelection)
        self._plugins_table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        pvheader = self._plugins_table.verticalHeader()
        if pvheader is not None:
            pvheader.setVisible(False)
        configure_balanced_table_header(self._plugins_table)
        layout.addWidget(self._plugins_table, 1)

    def _redistribute_tables(self) -> None:
        distribute_table_columns(self._sources_table, _SOURCES_TABLE_COLUMNS)
        distribute_table_columns(self._plugins_table, _PLUGINS_TABLE_COLUMNS)

    def showEvent(self, event: QShowEvent | None) -> None:  # noqa: N802
        super().showEvent(event)
        QTimer.singleShot(0, self._redistribute_tables)

    def resizeEvent(self, event: QResizeEvent | None) -> None:  # noqa: N802
        super().resizeEvent(event)
        self._redistribute_tables()

    def _can_access_source(self, source: GitSourceRecord) -> bool:
        return self._git_available or supports_https_fallback(source.url)

    def _apply_git_availability(self) -> None:
        ok = self._git_available
        self._git_missing_label.setVisible(not ok)
        self._recheck_git_btn.setVisible(not ok)
        self._url_input.setEnabled(True)
        self._ref_input.setEnabled(True)
        self._add_btn.setEnabled(not self._syncing_ids)
        has_accessible = any(self._can_access_source(s) for s in self._sources)
        self._check_all_btn.setEnabled(has_accessible and not self._checking_all)

    def _on_recheck_git(self) -> None:
        self._git_available = is_git_available()
        self._apply_git_availability()
        if self._git_available:
            self._status_label.setText(tr("已检测到系统 Git，可以添加第三方仓库。"))
            self.refresh_tables()
        else:
            self._status_label.setText(tr("仍未检测到系统 Git，请确认安装并已加入 PATH。"))

    def refresh_tables(self) -> None:
        if self._modal_depth > 0:
            self._refresh_deferred = True
            return
        self._sources = list(list_git_sources())
        self._apply_git_availability()
        self._render_sources_table()
        self._render_plugins_table()

    def _source_busy(self, source_id: str) -> bool:
        return (
            source_id in self._busy_sources
            or source_id in self._checking_source_ids
            or source_id in self._busy_plugin_sources.values()
        )

    def _exec_modal_confirmation(self, box: QMessageBox) -> int:
        self._modal_depth += 1
        try:
            return exec_styled_message_box(box)
        finally:
            self._modal_depth -= 1
            if self._modal_depth == 0 and (self._refresh_deferred or self._deferred_warnings):
                QTimer.singleShot(0, self._flush_deferred_ui)

    def _flush_deferred_ui(self) -> None:
        if sip.isdeleted(self) or self._modal_depth > 0:
            return
        if self._refresh_deferred:
            self._refresh_deferred = False
            self.refresh_tables()
        while self._deferred_warnings and self._modal_depth == 0:
            title, text = self._deferred_warnings.pop(0)
            QMessageBox.warning(self, title, text)

    def _show_warning(self, title: str, text: str) -> None:
        if self._modal_depth > 0:
            self._deferred_warnings.append((title, text))
            return
        QMessageBox.warning(self, title, text)

    def _render_sources_table(self) -> None:
        self._branch_combos.clear()
        self._sources_table.setRowCount(len(self._sources))
        for row, src in enumerate(self._sources):
            is_busy = self._source_busy(src.id)
            can_access = self._can_access_source(src)
            url_item = QTableWidgetItem(src.url)
            url_item.setToolTip(src.url)
            self._sources_table.setItem(row, 0, url_item)
            branch_combo = _BranchComboBox(self._sources_table)
            branch_combo.setProperty("repo_url", src.url)
            branch_combo.setup_items(src.ref)
            if src.url in self._branch_cache:
                branch_combo.set_branches(
                    self._branch_cache[src.url],
                    error=self._branch_errors.get(src.url, ""),
                )
            elif src.url in self._branch_errors:
                branch_combo.set_branches((), error=self._branch_errors[src.url])
            branch_combo.branches_requested.connect(
                lambda u=src.url: self._request_source_branches(u)
            )
            branch_combo.activated.connect(
                lambda _index, s=src, c=branch_combo: self._on_branch_selected(s, c)
            )
            branch_combo.setEnabled(can_access and not is_busy)
            if not can_access:
                branch_combo.setToolTip(tr("此仓库需要系统 Git 才能拉取或更新"))
            self._branch_combos[src.id] = branch_combo
            self._sources_table.setCellWidget(row, 1, branch_combo)

            commit_text = src.last_commit[:8] if src.last_commit else "-"
            if src.has_remote_update:
                commit_text = f"{commit_text} → {src.remote_commit[:8]}"
            self._sources_table.setItem(row, 2, QTableWidgetItem(commit_text))

            if src.id in self._busy_sources or src.id in self._checking_source_ids:
                status_text = tr("同步中…")
            elif src.has_remote_update:
                status_text = tr("有新提交（{count} 个插件）").format(count=len(src.plugins))
            elif src.scan_errors:
                status_text = tr("发现 {count} 个插件（{errs} 条告警）").format(
                    count=len(src.plugins), errs=len(src.scan_errors)
                )
            else:
                status_text = tr("已扫描 {count} 个插件").format(count=len(src.plugins))
            status_item = QTableWidgetItem(status_text)
            if src.scan_errors:
                status_item.setToolTip("\n".join(src.scan_errors))
            self._sources_table.setItem(row, 3, status_item)

            actions = QWidget(self._sources_table)
            actions_layout = QHBoxLayout(actions)
            actions_layout.setContentsMargins(4, 2, 4, 2)
            actions_layout.setSpacing(4)

            refresh_btn = QPushButton(tr("刷新"), actions)
            apply_button_style(refresh_btn, variant="neutral")
            refresh_btn.setEnabled(can_access and not is_busy)
            if not can_access:
                refresh_btn.setToolTip(tr("此仓库需要系统 Git 才能拉取或更新"))
            refresh_btn.clicked.connect(lambda _=False, s=src: self._start_sync_source(s.url, s.ref))
            actions_layout.addWidget(refresh_btn)

            remove_btn = QPushButton(tr("移除"), actions)
            apply_button_style(remove_btn, variant="neutral")
            remove_btn.setEnabled(not is_busy)
            remove_btn.clicked.connect(lambda _=False, s=src: self._on_remove_source(s))
            actions_layout.addWidget(remove_btn)

            self._sources_table.setCellWidget(row, 4, actions)
        distribute_table_columns(self._sources_table, _SOURCES_TABLE_COLUMNS)

    def _render_plugins_table(self) -> None:
        rows: list[tuple[GitSourceRecord, GitDiscoveredPlugin]] = []
        for src in self._sources:
            for plugin in src.plugins:
                rows.append((src, plugin))

        installed_map = self._installed_lookup()
        self._plugins_table.setRowCount(len(rows))
        for row, (src, plugin) in enumerate(rows):
            title = tr(plugin.name) if plugin.name else plugin.id
            if plugin.summary:
                title = f"{title}\n{plugin.summary}"
            title_item = QTableWidgetItem(title)
            if plugin.python_deps:
                title_item.setToolTip(
                    tr("额外 Python 依赖：{deps}").format(deps=", ".join(plugin.python_deps))
                )
            self._plugins_table.setItem(row, 0, title_item)
            self._plugins_table.setItem(row, 1, QTableWidgetItem(plugin.id))

            repo_item = QTableWidgetItem(_short_repo_label(src.url, src.ref))
            repo_item.setToolTip(f"{src.url} ({src.ref or tr('默认分支')}) / {plugin.subpath}")
            self._plugins_table.setItem(row, 2, repo_item)

            target_commit = src.remote_commit or src.last_commit
            ver_text = f"v{plugin.version}"
            if target_commit:
                ver_text = f"{ver_text} ({target_commit[:7]})"
            self._plugins_table.setItem(row, 3, QTableWidgetItem(ver_text))

            managed = get_managed_record(plugin.id)
            installed_info = installed_map.get(plugin.id)
            same_git_source = (
                managed is not None
                and managed.origin == "git"
                and (not managed.git_url or managed.git_url == src.url)
            )
            can_update = is_git_plugin_update_available(
                managed,
                source_commit=target_commit,
                remote_version=plugin.version,
                source_ref=src.ref,
                source_url=src.url,
            )

            if plugin.id in self._builtins:
                local_text = tr("与内置插件冲突")
            elif not plugin.compatible:
                local_text = tr("不兼容")
            elif same_git_source and managed is not None:
                if can_update:
                    local_text = tr("已安装 v{ver}（可更新）").format(ver=managed.version)
                else:
                    local_text = tr("已安装 v{ver}").format(ver=managed.version)
            elif managed is not None and managed.origin == "git":
                local_text = tr("已由其他 Git 仓库安装 v{ver}").format(ver=managed.version)
            elif managed is not None:
                local_text = tr("已由插件中心安装 v{ver}").format(ver=managed.version)
            elif installed_info is not None:
                local_text = tr("本地已有 v{ver}").format(ver=installed_info.version or "0.0.0")
            else:
                local_text = tr("未安装")

            local_item = QTableWidgetItem(local_text)
            if not plugin.compatible and plugin.incompatibility_reason:
                local_item.setToolTip(plugin.incompatibility_reason)
            self._plugins_table.setItem(row, 4, local_item)

            actions = QWidget(self._plugins_table)
            actions_layout = QHBoxLayout(actions)
            actions_layout.setContentsMargins(4, 2, 4, 2)
            actions_layout.setSpacing(6)

            is_busy = plugin.id in self._busy_plugins or self._source_busy(src.id)
            can_access = self._can_access_source(src)
            if is_busy:
                btn = QPushButton(tr("处理中…"), actions)
                apply_button_style(btn, variant="neutral")
                btn.setEnabled(False)
                actions_layout.addWidget(btn)
            elif plugin.id in self._builtins:
                btn = QPushButton(tr("内置插件"), actions)
                apply_button_style(btn, variant="neutral")
                btn.setEnabled(False)
                actions_layout.addWidget(btn)
            elif not plugin.compatible:
                btn = QPushButton(tr("不兼容"), actions)
                apply_button_style(btn, variant="neutral")
                btn.setEnabled(False)
                btn.setToolTip(plugin.incompatibility_reason)
                actions_layout.addWidget(btn)
            elif same_git_source:
                if can_update:
                    upd_btn = QPushButton(tr("更新"), actions)
                    apply_button_style(upd_btn, variant="action")
                    upd_btn.setEnabled(can_access)
                    if not can_access:
                        upd_btn.setToolTip(tr("此仓库需要系统 Git 才能拉取或更新"))
                    upd_btn.clicked.connect(
                        lambda _=False, sid=src.id, pid=plugin.id, need_refresh=src.has_remote_update: (
                            self._start_install_plugin(sid, pid, refresh=need_refresh)
                        )
                    )
                    actions_layout.addWidget(upd_btn)
                uninst_btn = QPushButton(tr("卸载"), actions)
                apply_button_style(uninst_btn, variant="neutral")
                uninst_btn.clicked.connect(lambda _=False, pid=plugin.id: self._on_uninstall_plugin(pid))
                actions_layout.addWidget(uninst_btn)
            else:
                inst_btn = QPushButton(tr("安装"), actions)
                apply_button_style(inst_btn, variant="action")
                inst_btn.setEnabled(can_access)
                if not can_access:
                    inst_btn.setToolTip(tr("此仓库需要系统 Git 才能拉取或更新"))
                inst_btn.clicked.connect(
                    lambda _=False, sid=src.id, pid=plugin.id, exists_store=(managed is not None and managed.origin != "git"), exists_other_git=(managed is not None and managed.origin == "git"): (
                        self._confirm_and_install(
                            sid,
                            pid,
                            overwrite_store=exists_store,
                            overwrite_other_git=exists_other_git,
                        )
                    )
                )
                actions_layout.addWidget(inst_btn)

            self._plugins_table.setCellWidget(row, 5, actions)
        distribute_table_columns(self._plugins_table, _PLUGINS_TABLE_COLUMNS)

    def _on_add_source(self) -> None:
        url = self._url_input.text().strip()
        ref = self._ref_input.text().strip()
        if not url:
            self._status_label.setText(tr("请输入 Git 仓库地址。"))
            return
        self._start_sync_source(url, ref)

    def _start_sync_source(self, url: str, ref: str) -> None:
        key = f"{url}@{ref}"
        target_id = ""
        try:
            norm_url, norm_ref = normalize_git_source(url, ref)
            target_id = make_repo_id(norm_url, norm_ref)
        except ValueError:
            norm_url, norm_ref = url, ref
        if target_id:
            if self._source_busy(target_id):
                return
            self._busy_sources.add(target_id)
            self._syncing_ids.add(target_id)
        self._add_btn.setEnabled(False)
        self._status_label.setText(tr("正在拉取并扫描仓库 {url}…").format(url=norm_url))
        self._render_sources_table()
        self._render_plugins_table()

        def _worker() -> None:
            try:
                rec = add_or_refresh_git_source(url, ref)
            except Exception as exc:  # noqa: BLE001
                if not sip.isdeleted(self):
                    self._source_failed.emit(target_id, key, str(exc))
                return
            if not sip.isdeleted(self):
                self._source_synced.emit(rec)

        threading.Thread(target=_worker, daemon=True, name="plugin-git-sync").start()

    def _on_source_synced(self, record: GitSourceRecord) -> None:
        self._busy_sources.discard(record.id)
        self._syncing_ids.discard(record.id)
        self._branch_cache.pop(record.url, None)
        self._branch_errors.pop(record.url, None)
        self._url_input.clear()
        self._ref_input.clear()
        self.refresh_tables()
        logger.info(
            "[plugin-git] 同步仓库 {} ({}) 完成，发现 {} 个插件（告警 {} 条）",
            sanitize_url_for_log(record.url),
            record.last_commit[:8] if record.last_commit else "-",
            len(record.plugins),
            len(record.scan_errors),
        )
        if record.plugins:
            msg = tr("已同步 {repo}（{sha}），发现 {count} 个插件。").format(
                repo=_short_repo_label(record.url, record.ref),
                sha=record.last_commit[:8],
                count=len(record.plugins),
            )
            if record.scan_errors:
                msg += " " + tr("另有 {errs} 条扫描告警。").format(errs=len(record.scan_errors))
            self._status_label.setText(msg)
        else:
            extra = f"（{record.scan_errors[0]}）" if record.scan_errors else ""
            self._status_label.setText(
                tr("已同步 {repo}，但未在根目录或子目录中找到有效 plugin.toml{extra}。").format(
                    repo=_short_repo_label(record.url, record.ref),
                    extra=extra,
                )
            )

    def _on_source_failed(self, source_id: str, source_key: str, error: str) -> None:
        if source_id:
            self._busy_sources.discard(source_id)
            self._syncing_ids.discard(source_id)
        self.refresh_tables()
        logger.error(
            "[plugin-git] 同步仓库失败 ({}): {}",
            sanitize_url_for_log(source_key),
            redact_url_credentials(error),
        )
        self._status_label.setText(tr("同步仓库失败：{err}").format(err=error))
        self._show_warning(tr("拉取 Git 仓库失败"), f"{source_key}\n\n{error}")

    def _request_source_branches(self, url: str) -> None:
        if url in self._branch_cache or url in self._branch_fetching:
            return
        self._branch_fetching.add(url)
        self._status_label.setText(tr("正在读取远端分支…"))
        for combo in self._branch_combos.values():
            if combo.property("repo_url") == url:
                combo.setToolTip(tr("正在读取远端分支…"))

        def _worker() -> None:
            try:
                branches = list_git_remote_branches(url)
            except Exception as exc:  # noqa: BLE001
                if not sip.isdeleted(self):
                    self._branches_loaded.emit(url, (), str(exc))
                return
            if not sip.isdeleted(self):
                self._branches_loaded.emit(url, tuple(branches), "")

        threading.Thread(target=_worker, daemon=True, name="plugin-git-branches").start()

    def _on_branches_loaded(self, url: str, branches: object, error: str) -> None:
        self._branch_fetching.discard(url)
        if error:
            safe_error = redact_url_credentials(error)
            self._branch_errors[url] = safe_error
            self._status_label.setText(tr("读取远端分支失败：{err}").format(err=safe_error))
        else:
            branch_seq = branches if isinstance(branches, (tuple, list)) else ()
            self._branch_cache[url] = tuple(
                str(item) for item in branch_seq if str(item).strip()
            )
            self._branch_errors.pop(url, None)
            if self._status_label.text() == tr("正在读取远端分支…"):
                self._status_label.clear()
        for combo in list(self._branch_combos.values()):
            if combo.property("repo_url") != url:
                continue
            combo.set_branches(
                self._branch_cache.get(url, ()),
                error=self._branch_errors.get(url, ""),
            )

    def _restore_branch_combo(self, source_id: str, combo: _BranchComboBox, ref: str) -> None:
        live = self._branch_combos.get(source_id)
        if live is not None and not sip.isdeleted(live):
            live.set_current_ref(ref)
        elif not sip.isdeleted(combo):
            combo.set_current_ref(ref)

    def _on_branch_selected(self, source: GitSourceRecord, combo: _BranchComboBox) -> None:
        new_ref = str(combo.currentData() or "")
        if new_ref == source.ref:
            return
        if self._source_busy(source.id):
            self._restore_branch_combo(source.id, combo, source.ref)
            return
        old_branch = source.ref or tr("默认分支")
        new_branch = new_ref or tr("默认分支")
        box = QMessageBox(
            QMessageBox.Icon.Question,
            tr("切换分支"),
            tr(
                "确定要将仓库「{url}」的分支从「{old}」切换到「{new}」吗？\n\n"
                "切换会重新拉取并扫描新分支，旧分支的本地缓存会删除；"
                "已安装的插件不会自动重装，需要在新分支的插件行点击「更新」或「安装」。"
            ).format(url=source.url, old=old_branch, new=new_branch),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel,
            self,
        )
        yes_btn = box.button(QMessageBox.StandardButton.Yes)
        cancel_btn = box.button(QMessageBox.StandardButton.Cancel)
        if yes_btn is not None:
            yes_btn.setText(tr("切换"))
        if cancel_btn is not None:
            cancel_btn.setText(tr("取消"))
        box.setDefaultButton(QMessageBox.StandardButton.Cancel)
        if self._exec_modal_confirmation(box) != QMessageBox.StandardButton.Yes:
            self._restore_branch_combo(source.id, combo, source.ref)
            return
        current_sources = list(list_git_sources()) if self._refresh_deferred else self._sources
        current_source = next((s for s in current_sources if s.id == source.id), None)
        if current_source is None or self._source_busy(source.id):
            self._restore_branch_combo(source.id, combo, source.ref)
            return
        try:
            target_id = make_repo_id(current_source.url, new_ref)
        except ValueError:
            self._restore_branch_combo(source.id, combo, current_source.ref)
            return
        if self._source_busy(target_id):
            self._restore_branch_combo(source.id, combo, current_source.ref)
            return
        self._start_switch_source_ref(current_source, new_ref)

    def _start_switch_source_ref(self, source: GitSourceRecord, new_ref: str) -> None:
        try:
            target_id = make_repo_id(source.url, new_ref)
        except ValueError as exc:
            self._on_source_switch_failed(source.id, str(exc))
            return
        if self._source_busy(source.id) or self._source_busy(target_id):
            return
        self._busy_sources.add(source.id)
        self._busy_sources.add(target_id)
        self._switch_targets[source.id] = target_id
        self._status_label.setText(
            tr("正在拉取并扫描仓库 {url}…").format(url=source.url)
        )
        QTimer.singleShot(0, self._render_sources_table)
        QTimer.singleShot(0, self._render_plugins_table)

        def _worker() -> None:
            try:
                rec = switch_git_source_ref(source.id, new_ref)
            except Exception as exc:  # noqa: BLE001
                if not sip.isdeleted(self):
                    self._source_switch_failed.emit(source.id, str(exc))
                return
            if not sip.isdeleted(self):
                self._source_switched.emit(source.id, rec)

        threading.Thread(
            target=_worker, daemon=True, name="plugin-git-switch-ref"
        ).start()

    def _on_source_switched(self, old_id: str, record: GitSourceRecord) -> None:
        self._busy_sources.discard(old_id)
        target_id = self._switch_targets.pop(old_id, "")
        if target_id:
            self._busy_sources.discard(target_id)
        self.refresh_tables()
        repo = _short_repo_label(record.url, record.ref)
        branch = record.ref or tr("默认分支")
        logger.info(
            "[plugin-git] 仓库 {} 切换至分支「{}」（{}），发现 {} 个插件",
            sanitize_url_for_log(record.url),
            branch,
            record.last_commit[:8] if record.last_commit else "-",
            len(record.plugins),
        )
        msg = tr("已将仓库 {repo} 切换到分支「{branch}」（{sha}），发现 {count} 个插件。").format(
            repo=repo,
            branch=branch,
            sha=record.last_commit[:8] if record.last_commit else "-",
            count=len(record.plugins),
        )
        if record.scan_errors:
            if record.plugins:
                msg += " " + tr("另有 {errs} 条扫描告警。").format(errs=len(record.scan_errors))
            else:
                msg += f"（{record.scan_errors[0]}）"
        self._status_label.setText(msg)

    def _on_source_switch_failed(self, old_id: str, error: str) -> None:
        self._busy_sources.discard(old_id)
        target_id = self._switch_targets.pop(old_id, "")
        if target_id:
            self._busy_sources.discard(target_id)
        self.refresh_tables()
        logger.error(
            "[plugin-git] 切换分支失败 ({}): {}",
            old_id,
            redact_url_credentials(error),
        )
        self._status_label.setText(tr("切换分支失败：{err}").format(err=error))
        self._show_warning(tr("切换分支失败"), error)

    def _on_check_all_updates(self) -> None:
        accessible_ids = [
            s.id
            for s in self._sources
            if self._can_access_source(s) and not self._source_busy(s.id)
        ]
        if self._checking_all or not accessible_ids:
            return
        self._checking_all = True
        self._checking_source_ids.update(accessible_ids)
        self._check_all_btn.setEnabled(False)
        self._status_label.setText(tr("正在检查已添加仓库的远端更新…"))
        self._render_sources_table()
        self._render_plugins_table()
        source_ids = accessible_ids

        def _worker() -> None:
            updated_count = 0
            failed_msgs: list[str] = []
            for sid in source_ids:
                try:
                    rec = check_git_source_update(sid)
                    if rec.has_remote_update:
                        updated_count += 1
                except Exception as exc:  # noqa: BLE001
                    failed_msgs.append(str(exc))
            if not sip.isdeleted(self):
                self._updates_checked.emit(len(source_ids), updated_count, "；".join(failed_msgs[:2]))

        threading.Thread(target=_worker, daemon=True, name="plugin-git-check-updates").start()

    def _on_updates_checked(self, total: int, updated: int, err: str) -> None:
        self._checking_all = False
        self._checking_source_ids.clear()
        self.refresh_tables()
        if err:
            self._status_label.setText(
                tr("已检查 {total} 个仓库，发现 {updated} 个有新提交；部分失败：{err}").format(
                    total=total, updated=updated, err=err
                )
            )
        elif updated:
            self._status_label.setText(
                tr("已检查 {total} 个仓库，发现 {updated} 个仓库有新提交，可点击对应插件的「更新」。").format(
                    total=total, updated=updated
                )
            )
        else:
            self._status_label.setText(
                tr("已检查 {total} 个仓库，均已是最新提交。").format(total=total)
            )

    def _on_remove_source(self, source: GitSourceRecord) -> None:
        box = QMessageBox(
            QMessageBox.Icon.Question,
            tr("移除 Git 仓库源"),
            tr(
                "确定要移除仓库「{url}」吗？\n\n"
                "移除仓库源只会删除本地拉取缓存，已安装的插件仍会保留，可在「已安装」或对应位置单独卸载。"
            ).format(url=source.url),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel,
            self,
        )
        yes_btn = box.button(QMessageBox.StandardButton.Yes)
        cancel_btn = box.button(QMessageBox.StandardButton.Cancel)
        if yes_btn is not None:
            yes_btn.setText(tr("移除"))
        if cancel_btn is not None:
            cancel_btn.setText(tr("取消"))
        box.setDefaultButton(QMessageBox.StandardButton.Cancel)
        if self._exec_modal_confirmation(box) != QMessageBox.StandardButton.Yes:
            return
        if self._source_busy(source.id):
            return
        if remove_git_source(source.id):
            self.refresh_tables()
            self._status_label.setText(tr("已移除仓库源：{url}").format(url=source.url))

    def _confirm_and_install(
        self,
        source_id: str,
        plugin_id: str,
        *,
        overwrite_store: bool = False,
        overwrite_other_git: bool = False,
    ) -> None:
        if overwrite_store or overwrite_other_git:
            detail = (
                tr("插件「{pid}」当前已通过插件中心安装。\n\n是否使用此第三方 Git 仓库中的版本覆盖它？")
                if overwrite_store
                else tr("插件「{pid}」当前已由其他 Git 仓库安装。\n\n是否改用此仓库中的版本覆盖它？")
            )
            box = QMessageBox(
                QMessageBox.Icon.Warning,
                tr("覆盖已安装插件"),
                detail.format(pid=plugin_id),
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel,
                self,
            )
            yes_btn = box.button(QMessageBox.StandardButton.Yes)
            cancel_btn = box.button(QMessageBox.StandardButton.Cancel)
            if yes_btn is not None:
                yes_btn.setText(tr("确认覆盖"))
            if cancel_btn is not None:
                cancel_btn.setText(tr("取消"))
            box.setDefaultButton(QMessageBox.StandardButton.Cancel)
            if self._exec_modal_confirmation(box) != QMessageBox.StandardButton.Yes:
                return
        self._start_install_plugin(source_id, plugin_id, refresh=False)

    def _start_install_plugin(
        self,
        source_id: str,
        plugin_id: str,
        *,
        refresh: bool,
    ) -> None:
        if plugin_id in self._busy_plugins:
            return
        was_managed = get_managed_record(plugin_id) is not None
        self._busy_plugins.add(plugin_id)
        self._busy_plugin_sources[plugin_id] = source_id
        self._status_label.setText(tr("正在下载第三方插件 {pid}…").format(pid=plugin_id))
        self._render_sources_table()
        self._render_plugins_table()

        def _worker() -> None:
            try:
                rec = install_plugin_from_git_source(
                    source_id,
                    plugin_id,
                    refresh=refresh,
                    on_progress=lambda msg: (
                        self._install_progress.emit(plugin_id, msg)
                        if not sip.isdeleted(self)
                        else None
                    ),
                )
            except Exception as exc:  # noqa: BLE001
                if not sip.isdeleted(self):
                    self._install_failed.emit(plugin_id, str(exc))
                return
            if not sip.isdeleted(self):
                self._install_done.emit(rec.id, rec.version, was_managed)

        threading.Thread(target=_worker, daemon=True, name=f"plugin-git-install-{plugin_id}").start()

    def _is_managed_plugin_enabled(self, plugin_id: str) -> bool:
        if self._managed_enabled_lookup is not None:
            return bool(self._managed_enabled_lookup(plugin_id))
        return plugin_id not in set(load_disabled_plugins())

    def _on_install_progress(self, plugin_id: str, message: str) -> None:
        if plugin_id in self._busy_plugins and message:
            self._status_label.setText(f"[{plugin_id}] {message}")

    def _on_install_done(self, plugin_id: str, version: str, was_managed: bool) -> None:
        self._busy_plugins.discard(plugin_id)
        self._busy_plugin_sources.pop(plugin_id, None)
        self.plugin_installed.emit(plugin_id, version, was_managed)
        self.refresh_tables()
        logger.info(
            "[plugin-git] 第三方插件 {} v{} {}完成",
            plugin_id,
            version,
            "更新" if was_managed else "安装",
        )
        if not was_managed:
            msg = tr("第三方插件 {pid} v{ver} 已下载（默认未启用），请前往「已安装」页签勾选并保存后生效。").format(
                pid=plugin_id, ver=version
            )
        elif self._is_managed_plugin_enabled(plugin_id):
            msg = tr("第三方插件 {pid} 已更新至 v{ver}（已启用），重启律匠后生效。").format(
                pid=plugin_id, ver=version
            )
        else:
            msg = tr("第三方插件 {pid} 已更新至 v{ver}（当前未启用），如需使用请前往「已安装」页签勾选并保存。").format(
                pid=plugin_id, ver=version
            )
        self._status_label.setText(msg)

    def _on_install_failed(self, plugin_id: str, error: str) -> None:
        self._busy_plugins.discard(plugin_id)
        self._busy_plugin_sources.pop(plugin_id, None)
        self.refresh_tables()
        logger.error(
            "[plugin-git] 安装/更新第三方插件 {} 失败: {}",
            plugin_id,
            redact_url_credentials(error),
        )
        self._status_label.setText(tr("下载插件 {pid} 失败：{err}").format(pid=plugin_id, err=error))
        self._show_warning(tr("第三方插件下载失败"), f"{plugin_id}: {error}")

    def _on_uninstall_plugin(self, plugin_id: str) -> None:
        if uninstall_managed_plugin(plugin_id):
            self.refresh_tables()
            self._status_label.setText(
                tr("第三方插件 {pid} 已卸载。").format(pid=plugin_id)
            )
            self.plugin_uninstalled.emit(plugin_id)
