"""插件管理对话框（通用 → 插件管理）。

允许用户设置哪些已安装插件在下次启动时不加载（持久化到 ``session.json`` 的
``plugins.disabled`` 节点）。界面回显已保存的待生效配置，处理前置依赖
自动勾选与下游级联停用提示，并在保存变更后询问是否立即重启。
"""
from __future__ import annotations

import threading

from PyQt6.QtCore import Qt, pyqtSignal
from PyQt6.QtGui import QCloseEvent
from PyQt6.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QDialog,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QMessageBox,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from ..core.config import load_disabled_plugins, save_disabled_plugins
from ..core.license import has_feature
from ..i18n import tr
from ..runtime.plugins import (
    InstalledPluginInfo,
    get_plugin_host,
    inspect_installed_plugins,
)
from ..runtime.plugins.store import (
    RemotePluginOffer,
    download_and_install_plugin,
    fetch_remote_catalog,
    get_managed_record,
    is_update_available,
    uninstall_managed_plugin,
)
from .widgets.button_styles import apply_button_style, exec_styled_message_box


def _source_label(source: str, tier: str = "") -> str:
    if source == "builtin":
        return tr("内置")
    if source == "managed":
        return tr("已下载（会员）") if tier == "member" else tr("已下载（公开）")
    if source == "external_dir":
        return tr("外置目录")
    if source == "external_zip":
        return tr("外置压缩包")
    if source == "explicit_path":
        return tr("指定路径")
    return source


class PluginManagerDialog(QDialog):
    """管理已安装插件启停，并从插件中心发现、下载、更新与卸载公开/会员插件。"""

    restart_requested = pyqtSignal()
    _catalog_loaded = pyqtSignal(object)
    _catalog_failed = pyqtSignal(str)
    _install_finished = pyqtSignal(str, str)
    _install_failed = pyqtSignal(str, str)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setWindowTitle(tr("插件管理"))
        self.setMinimumSize(780, 480)
        self._bypass_close_guard = False

        self._host = get_plugin_host()
        self._installed: tuple[InstalledPluginInfo, ...] = inspect_installed_plugins(
            host=self._host
        )
        self._info_by_id: dict[str, InstalledPluginInfo] = {
            info.id: info for info in self._installed
        }
        self._loaded_ids: set[str] = set(self._host.app_ids())
        self._skipped_by_id = {
            item.plugin_id: item for item in self._host.skipped_plugins()
        }
        self._failed_by_id = {
            item.plugin_id: item for item in self._host.failed_plugins()
        }

        self._saved_disabled: set[str] = set(load_disabled_plugins())
        self._draft_disabled: set[str] = set(self._saved_disabled)
        self._checkboxes: dict[str, QCheckBox] = {}
        self._row_by_id: dict[str, int] = {}

        self._remote_offers: list[RemotePluginOffer] = []
        self._catalog_requested = False
        self._catalog_loading = False
        self._busy_plugins: set[str] = set()

        self._catalog_loaded.connect(self._on_catalog_loaded)
        self._catalog_failed.connect(self._on_catalog_failed)
        self._install_finished.connect(self._on_install_finished)
        self._install_failed.connect(self._on_install_failed)

        self._setup_ui()
        self._refresh_rows()

    def _setup_ui(self) -> None:
        root_layout = QVBoxLayout(self)
        root_layout.setSpacing(10)

        self._tabs = QTabWidget(self)
        self._tabs.currentChanged.connect(self._on_tab_changed)
        root_layout.addWidget(self._tabs, 1)

        # ── Tab 1: 已安装 ──
        installed_page = QWidget(self._tabs)
        layout = QVBoxLayout(installed_page)
        layout.setSpacing(10)

        intro = QLabel(
            tr(
                "勾选要启用的插件；取消勾选的插件将在下次启动时不加载。"
                "如果基础插件被停用，强依赖它的下游插件也会一并跳过。"
            )
        )
        intro.setWordWrap(True)
        layout.addWidget(intro)

        self._table = QTableWidget(len(self._installed), 6, installed_page)
        self._table.setHorizontalHeaderLabels([
            tr("启用"),
            tr("插件"),
            tr("ID"),
            tr("来源与版本"),
            tr("前置依赖"),
            tr("状态"),
        ])
        self._table.setSelectionMode(QAbstractItemView.SelectionMode.NoSelection)
        self._table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        vheader = self._table.verticalHeader()
        if vheader is not None:
            vheader.setVisible(False)
        hheader = self._table.horizontalHeader()
        if hheader is not None:
            hheader.setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
            hheader.setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
            hheader.setSectionResizeMode(2, QHeaderView.ResizeMode.ResizeToContents)
            hheader.setSectionResizeMode(3, QHeaderView.ResizeMode.ResizeToContents)
            hheader.setSectionResizeMode(4, QHeaderView.ResizeMode.ResizeToContents)
            hheader.setSectionResizeMode(5, QHeaderView.ResizeMode.Stretch)

        self._populate_installed_table()
        layout.addWidget(self._table, 1)

        self._notice_label = QLabel(installed_page)
        self._notice_label.setWordWrap(True)
        self._notice_label.setProperty("status", "warning")
        self._notice_label.hide()
        layout.addWidget(self._notice_label)

        self._tabs.addTab(installed_page, tr("已安装"))

        # ── Tab 2: 插件中心 ──
        store_page = QWidget(self._tabs)
        store_layout = QVBoxLayout(store_page)
        store_layout.setSpacing(10)

        store_top = QHBoxLayout()
        self._store_status_label = QLabel(
            tr("公开插件可直接下载；会员插件需要激活 Lv1 后下载启用。"),
            store_page,
        )
        self._store_status_label.setWordWrap(True)
        store_top.addWidget(self._store_status_label, 1)

        self._refresh_store_btn = QPushButton(tr("刷新目录"), store_page)
        self._refresh_store_btn.clicked.connect(self._refresh_remote_catalog)
        apply_button_style(self._refresh_store_btn, variant="neutral")
        store_top.addWidget(self._refresh_store_btn)
        store_layout.addLayout(store_top)

        self._store_table = QTableWidget(0, 5, store_page)
        self._store_table.setHorizontalHeaderLabels([
            tr("插件"),
            tr("通道"),
            tr("可用版本"),
            tr("本地状态"),
            tr("操作"),
        ])
        self._store_table.setSelectionMode(QAbstractItemView.SelectionMode.NoSelection)
        self._store_table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        svheader = self._store_table.verticalHeader()
        if svheader is not None:
            svheader.setVisible(False)
        shheader = self._store_table.horizontalHeader()
        if shheader is not None:
            shheader.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
            shheader.setSectionResizeMode(1, QHeaderView.ResizeMode.ResizeToContents)
            shheader.setSectionResizeMode(2, QHeaderView.ResizeMode.ResizeToContents)
            shheader.setSectionResizeMode(3, QHeaderView.ResizeMode.ResizeToContents)
            shheader.setSectionResizeMode(4, QHeaderView.ResizeMode.ResizeToContents)
        store_layout.addWidget(self._store_table, 1)

        self._tabs.addTab(store_page, tr("插件中心"))

        # ── 底部按钮栏 ──
        btn_row = QHBoxLayout()
        self._enable_all_btn = QPushButton(tr("全部启用"), self)
        self._enable_all_btn.clicked.connect(self._on_enable_all)
        btn_row.addWidget(self._enable_all_btn)

        self._save_btn = QPushButton(tr("保存"), self)
        self._save_btn.setEnabled(False)
        self._save_btn.clicked.connect(self._on_save)
        btn_row.addWidget(self._save_btn)

        btn_row.addStretch()

        self._close_btn = QPushButton(tr("关闭"), self)
        self._close_btn.clicked.connect(self.close)
        btn_row.addWidget(self._close_btn)

        apply_button_style(self._enable_all_btn, variant="neutral")
        apply_button_style(self._save_btn, variant="action")
        apply_button_style(self._close_btn, variant="neutral")
        root_layout.addLayout(btn_row)

    def _populate_installed_table(self) -> None:
        self._table.setRowCount(len(self._installed))
        self._checkboxes.clear()
        self._row_by_id.clear()

        for row, info in enumerate(self._installed):
            self._row_by_id[info.id] = row

            box = QCheckBox(self._table)
            box.setChecked(info.id not in self._draft_disabled)
            box.toggled.connect(
                lambda checked, pid=info.id: self._on_plugin_toggled(pid, checked)
            )
            cell = QWidget(self._table)
            cell_layout = QHBoxLayout(cell)
            cell_layout.setContentsMargins(6, 0, 6, 0)
            cell_layout.setAlignment(Qt.AlignmentFlag.AlignCenter)
            cell_layout.addWidget(box)
            self._table.setCellWidget(row, 0, cell)
            self._checkboxes[info.id] = box

            display_name = tr(info.name) if info.name else info.id
            self._table.setItem(row, 1, QTableWidgetItem(display_name))
            self._table.setItem(row, 2, QTableWidgetItem(info.id))

            tier = info.manifest.tier if info.manifest is not None else ""
            source_label = _source_label(info.source, tier)
            ver_text = info.version or "0.0.0"
            self._table.setItem(row, 3, QTableWidgetItem(f"{source_label} · v{ver_text}"))

            req_names = [
                self._display_name(req_id) for req_id in info.requires
            ]
            req_text = "、".join(req_names) if req_names else tr("无")
            self._table.setItem(row, 4, QTableWidgetItem(req_text))
            self._table.setItem(row, 5, QTableWidgetItem(""))

    def _on_tab_changed(self, index: int) -> None:
        if index == 1 and not self._catalog_requested:
            self._refresh_remote_catalog()

    def _refresh_remote_catalog(self) -> None:
        if self._catalog_loading:
            return
        self._catalog_requested = True
        self._catalog_loading = True
        self._refresh_store_btn.setEnabled(False)
        self._store_status_label.setText(tr("正在获取插件目录…"))

        def _worker() -> None:
            try:
                offers = fetch_remote_catalog()
            except Exception as exc:  # noqa: BLE001
                self._catalog_failed.emit(str(exc))
                return
            self._catalog_loaded.emit(offers)

        threading.Thread(target=_worker, daemon=True, name="plugin-catalog-fetch").start()

    def _on_catalog_loaded(self, offers: list[RemotePluginOffer]) -> None:
        self._catalog_loading = False
        self._refresh_store_btn.setEnabled(True)
        self._remote_offers = list(offers)
        if not self._remote_offers:
            self._store_status_label.setText(tr("当前没有适用于本版本的远程插件。"))
        else:
            self._store_status_label.setText(
                tr("共发现 {count} 个可用插件。公开插件可直接下载，会员插件需激活 Lv1。").format(
                    count=len(self._remote_offers)
                )
            )
        self._render_store_table()

    def _on_catalog_failed(self, error: str) -> None:
        self._catalog_loading = False
        self._refresh_store_btn.setEnabled(True)
        self._store_status_label.setText(tr("拉取插件目录失败：{err}").format(err=error))

    def _render_store_table(self) -> None:
        self._store_table.setRowCount(len(self._remote_offers))
        lv1_ok = has_feature("lv1")

        for row, offer in enumerate(self._remote_offers):
            title = f"{tr(offer.name)} ({offer.id})" if offer.name and offer.name != offer.id else offer.id
            if offer.summary:
                title = f"{title}\n{offer.summary}"
            self._store_table.setItem(row, 0, QTableWidgetItem(title))

            tier_text = tr("会员 · Lv1") if offer.tier == "member" else tr("公开")
            self._store_table.setItem(row, 1, QTableWidgetItem(tier_text))
            self._store_table.setItem(row, 2, QTableWidgetItem(f"v{offer.version}"))

            managed = get_managed_record(offer.id)
            installed_info = self._info_by_id.get(offer.id)
            if managed is not None:
                if is_update_available(managed.version, offer.version):
                    local_text = tr("已安装 v{ver}（可更新）").format(ver=managed.version)
                else:
                    local_text = tr("已安装 v{ver}").format(ver=managed.version)
            elif installed_info is not None:
                local_text = tr("本地已有 v{ver}").format(ver=installed_info.version or "0.0.0")
            else:
                local_text = tr("未安装")
            self._store_table.setItem(row, 3, QTableWidgetItem(local_text))

            actions_widget = QWidget(self._store_table)
            actions_layout = QHBoxLayout(actions_widget)
            actions_layout.setContentsMargins(4, 2, 4, 2)
            actions_layout.setSpacing(6)

            is_busy = offer.id in self._busy_plugins
            if is_busy:
                btn = QPushButton(tr("处理中…"), actions_widget)
                btn.setEnabled(False)
                actions_layout.addWidget(btn)
            elif offer.tier == "member" and not lv1_ok and managed is None:
                btn = QPushButton(tr("需激活 Lv1"), actions_widget)
                btn.setEnabled(False)
                btn.setToolTip(tr("请先在「设置 → 功能激活」中激活 Lv1"))
                actions_layout.addWidget(btn)
            else:
                if managed is None:
                    btn = QPushButton(tr("下载安装"), actions_widget)
                    apply_button_style(btn, variant="action")
                    btn.clicked.connect(lambda _=False, o=offer: self._start_install(o))
                    actions_layout.addWidget(btn)
                else:
                    if is_update_available(managed.version, offer.version):
                        upd_btn = QPushButton(tr("更新"), actions_widget)
                        apply_button_style(upd_btn, variant="action")
                        upd_btn.clicked.connect(lambda _=False, o=offer: self._start_install(o))
                        actions_layout.addWidget(upd_btn)
                    uninst_btn = QPushButton(tr("卸载"), actions_widget)
                    apply_button_style(uninst_btn, variant="neutral")
                    uninst_btn.clicked.connect(lambda _=False, pid=offer.id: self._uninstall_plugin(pid))
                    actions_layout.addWidget(uninst_btn)

            self._store_table.setCellWidget(row, 4, actions_widget)
            self._store_table.resizeRowToContents(row)

    def _start_install(self, offer: RemotePluginOffer) -> None:
        if offer.id in self._busy_plugins:
            return
        self._busy_plugins.add(offer.id)
        self._store_status_label.setText(tr("正在下载并安装 {name} v{ver}…").format(name=offer.name, ver=offer.version))
        self._render_store_table()

        def _worker() -> None:
            try:
                rec = download_and_install_plugin(offer)
            except Exception as exc:  # noqa: BLE001
                self._install_failed.emit(offer.id, str(exc))
                return
            self._install_finished.emit(rec.id, rec.version)

        threading.Thread(target=_worker, daemon=True, name=f"plugin-install-{offer.id}").start()

    def _on_install_finished(self, plugin_id: str, version: str) -> None:
        self._busy_plugins.discard(plugin_id)
        self._reload_installed_list()
        self._render_store_table()
        self._store_status_label.setText(
            tr("插件 {pid} v{ver} 已安装，重启律匠后生效。").format(pid=plugin_id, ver=version)
        )
        self._prompt_restart()

    def _on_install_failed(self, plugin_id: str, error: str) -> None:
        self._busy_plugins.discard(plugin_id)
        self._render_store_table()
        self._store_status_label.setText(tr("安装插件 {pid} 失败：{err}").format(pid=plugin_id, err=error))
        QMessageBox.warning(self, tr("插件安装失败"), f"{plugin_id}: {error}")

    def _uninstall_plugin(self, plugin_id: str) -> None:
        if uninstall_managed_plugin(plugin_id):
            self._reload_installed_list()
            self._render_store_table()
            self._store_status_label.setText(
                tr("插件 {pid} 已卸载，重启律匠后生效。").format(pid=plugin_id)
            )
            self._prompt_restart()

    def _reload_installed_list(self) -> None:
        self._installed = inspect_installed_plugins(host=self._host)
        self._info_by_id = {info.id: info for info in self._installed}
        self._populate_installed_table()
        self._refresh_rows()
    def _display_name(self, plugin_id: str) -> str:
        info = self._info_by_id.get(plugin_id)
        if info is None:
            return plugin_id
        return tr(info.name) if info.name else plugin_id

    def _transitive_requires(self, plugin_id: str) -> list[str]:
        ordered: list[str] = []
        visited: set[str] = set()

        def _visit(pid: str) -> None:
            info = self._info_by_id.get(pid)
            if info is None:
                return
            for req in info.requires:
                if req not in visited and req in self._info_by_id:
                    visited.add(req)
                    _visit(req)
                    ordered.append(req)

        _visit(plugin_id)
        return ordered

    def _effective_cascade_reasons(self, disabled_set: set[str]) -> dict[str, list[str]]:
        """计算在给定停用集合下，所有下游插件的级联停用原因。"""
        effective = set(disabled_set)
        cascade: dict[str, list[str]] = {}
        while True:
            changed = False
            for info in self._installed:
                if info.id in effective:
                    continue
                blocked_by = [req for req in info.requires if req in effective]
                if blocked_by:
                    effective.add(info.id)
                    cascade[info.id] = blocked_by
                    changed = True
            if not changed:
                break
        return cascade

    def _on_plugin_toggled(self, plugin_id: str, checked: bool) -> None:
        if checked:
            self._draft_disabled.discard(plugin_id)
            auto_enabled: list[str] = []
            for req_id in self._transitive_requires(plugin_id):
                if req_id in self._draft_disabled:
                    self._draft_disabled.discard(req_id)
                    box = self._checkboxes.get(req_id)
                    if box is not None:
                        box.blockSignals(True)
                        box.setChecked(True)
                        box.blockSignals(False)
                    auto_enabled.append(self._display_name(req_id))
            if auto_enabled:
                self._show_notice(
                    tr("已自动勾选前置依赖：{deps}").format(deps="、".join(auto_enabled))
                )
            else:
                self._clear_notice()
        else:
            self._draft_disabled.add(plugin_id)
            self._clear_notice()
        self._refresh_rows()

    def _on_enable_all(self) -> None:
        self._draft_disabled.clear()
        for box in self._checkboxes.values():
            box.blockSignals(True)
            box.setChecked(True)
            box.blockSignals(False)
        self._clear_notice()
        self._refresh_rows()

    def _show_notice(self, text: str) -> None:
        self._notice_label.setText(text)
        self._notice_label.show()

    def _clear_notice(self) -> None:
        self._notice_label.clear()
        self._notice_label.hide()

    def _runtime_status_text(self, plugin_id: str) -> str:
        if plugin_id in self._loaded_ids:
            return tr("已加载")
        skipped = self._skipped_by_id.get(plugin_id)
        if skipped is not None:
            if skipped.cause == "dependency_disabled":
                return tr("已跳过（依赖停用）")
            if skipped.cause == "entitlement":
                return tr("已跳过（需激活 Lv1）")
            return tr("已停用")
        failed = self._failed_by_id.get(plugin_id)
        if failed is not None:
            return tr("加载失败：{err}").format(err=failed.error)
        return tr("未加载")

    def _refresh_rows(self) -> None:
        cascade = self._effective_cascade_reasons(self._draft_disabled)
        saved_cascade = self._effective_cascade_reasons(self._saved_disabled)
        self._save_btn.setEnabled(self._has_unsaved_changes())
        self._enable_all_btn.setEnabled(bool(self._draft_disabled))

        for info in self._installed:
            row = self._row_by_id[info.id]
            status_item = self._table.item(row, 5)
            if status_item is None:
                continue
            runtime_text = self._runtime_status_text(info.id)
            notes: list[str] = []

            if info.id in cascade:
                deps = "、".join(self._display_name(d) for d in cascade[info.id])
                notes.append(tr("依赖「{deps}」已停用，下次启动将一并跳过").format(deps=deps))
            elif info.id in self._draft_disabled and info.id in self._loaded_ids:
                notes.append(tr("下次启动生效（停用）"))
            elif (
                info.id not in self._draft_disabled
                and info.id not in cascade
                and info.id not in self._loaded_ids
                and info.id in (self._saved_disabled | set(saved_cascade) | set(self._skipped_by_id))
            ):
                notes.append(tr("下次启动生效（启用）"))
            elif info.id in self._saved_disabled and info.id not in self._draft_disabled:
                notes.append(tr("待保存（启用）"))

            status_item.setText(
                f"{runtime_text} · {'；'.join(notes)}" if notes else runtime_text
            )

    def _has_unsaved_changes(self) -> bool:
        return self._draft_disabled != self._saved_disabled

    def _runtime_differs_from_saved(self) -> bool:
        saved_cascade = self._effective_cascade_reasons(self._saved_disabled)
        effective_disabled = self._saved_disabled | set(saved_cascade)
        for info in self._installed:
            if info.id in self._loaded_ids and info.id in effective_disabled:
                return True
            if info.id in self._skipped_by_id and info.id not in effective_disabled:
                return True
        return False

    def _on_save(self) -> bool:
        saved = save_disabled_plugins(self._draft_disabled)
        self._saved_disabled = set(saved)
        self._draft_disabled = set(saved)
        self._refresh_rows()
        if self._runtime_differs_from_saved():
            self._prompt_restart()
        return True

    def _prompt_restart(self) -> None:
        box = QMessageBox(
            QMessageBox.Icon.Question,
            tr("重启以应用插件变更"),
            tr(
                "插件启用设置已保存，需重启律匠后生效。\n\n"
                "是否立即重启？选择「稍后重启」不会撤销已保存的修改，下次启动程序时自动生效。"
            ),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            self,
        )
        restart_btn = box.button(QMessageBox.StandardButton.Yes)
        later_btn = box.button(QMessageBox.StandardButton.No)
        if restart_btn is not None:
            restart_btn.setText(tr("立即重启"))
        if later_btn is not None:
            later_btn.setText(tr("稍后重启"))
        box.setDefaultButton(QMessageBox.StandardButton.Yes)
        if exec_styled_message_box(box) == QMessageBox.StandardButton.Yes:
            self.restart_requested.emit()
            self._bypass_close_guard = True
            self.accept()

    def _confirm_discard_on_close(self) -> bool:
        if self._bypass_close_guard or not self._has_unsaved_changes():
            return True
        box = QMessageBox(
            QMessageBox.Icon.Question,
            tr("未保存的插件变更"),
            tr("当前有未保存的插件启停修改，确定要放弃吗？"),
            QMessageBox.StandardButton.Discard | QMessageBox.StandardButton.Cancel,
            self,
        )
        discard_btn = box.button(QMessageBox.StandardButton.Discard)
        cancel_btn = box.button(QMessageBox.StandardButton.Cancel)
        if discard_btn is not None:
            discard_btn.setText(tr("放弃修改"))
        if cancel_btn is not None:
            cancel_btn.setText(tr("取消"))
        box.setDefaultButton(QMessageBox.StandardButton.Cancel)
        return exec_styled_message_box(box) == QMessageBox.StandardButton.Discard

    def closeEvent(self, event: QCloseEvent | None) -> None:  # noqa: N802
        if event is not None and not self._confirm_discard_on_close():
            event.ignore()
            return
        # QDialog.closeEvent 会再调用 reject()。确认过一次后放行，避免同一份修改问两遍。
        self._bypass_close_guard = True
        super().closeEvent(event)

    def reject(self) -> None:
        if not self._confirm_discard_on_close():
            return
        self._bypass_close_guard = True
        super().reject()
