"""插件管理对话框（通用 → 插件管理）。

允许用户设置哪些已安装插件在下次启动时不加载（持久化到 ``session.json`` 的
``plugins.disabled`` 节点）。界面回显已保存的待生效配置，处理前置依赖
自动勾选与下游级联停用提示，并在保存变更后询问是否立即重启。
"""
from __future__ import annotations

import threading

from loguru import logger
from PyQt6 import sip
from PyQt6.QtCore import Qt, QTimer, pyqtSignal
from PyQt6.QtGui import QCloseEvent, QResizeEvent, QShowEvent
from PyQt6.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QDialog,
    QHBoxLayout,
    QLabel,
    QMessageBox,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from ..core.config import (
    load_disabled_plugins,
    load_ui_page_state,
    save_disabled_plugins,
    update_ui_page_state,
)
from ..core.config.session import (
    is_third_party_plugin_risk_accepted,
    load_preferred_plugin_sources,
    save_preferred_plugin_sources,
    set_third_party_plugin_risk_accepted,
)
from ..core.license import has_feature
from ..i18n import tr
from ..runtime.plugins import (
    InstalledPluginInfo,
    get_plugin_host,
)
from ..runtime.plugins.git_source import is_running_as_admin
from ..runtime.plugins.loader import inspect_installed_plugin_candidates
from ..runtime.plugins.store import (
    RemotePluginOffer,
    download_and_install_plugin,
    fetch_remote_catalog,
    get_managed_record,
    is_offer_update_available,
    uninstall_managed_plugin,
)
from .plugins_git_tab import ThirdPartyPluginsTab
from .widgets.button_styles import apply_button_style, exec_styled_message_box
from .widgets.table_layout import (
    ColumnSpec,
    configure_balanced_table_header,
    distribute_table_columns,
)

_UI_STATE_PAGE = "plugin_manager"
_MIN_DIALOG_WIDTH = 780
_MIN_DIALOG_HEIGHT = 480

_INSTALLED_TABLE_COLUMNS: tuple[ColumnSpec, ...] = (
    ColumnSpec(weight=0.0, min_width=48, padding=12),
    ColumnSpec(weight=1.4, min_width=100, max_natural=220, padding=22),
    ColumnSpec(weight=1.0, min_width=90, max_natural=180, padding=22),
    ColumnSpec(weight=1.0, min_width=96, max_natural=160, padding=22),
    ColumnSpec(weight=0.6, min_width=72, max_natural=120, padding=20),
    ColumnSpec(weight=1.0, min_width=88, max_natural=180, padding=22),
    ColumnSpec(weight=2.2, min_width=120, max_natural=280, padding=22),
)

_STORE_TABLE_COLUMNS: tuple[ColumnSpec, ...] = (
    ColumnSpec(weight=2.6, min_width=180, max_natural=320, padding=24),
    ColumnSpec(weight=0.8, min_width=84, max_natural=140, padding=22),
    ColumnSpec(weight=0.8, min_width=84, max_natural=140, padding=22),
    ColumnSpec(weight=1.6, min_width=120, max_natural=240, padding=22),
    ColumnSpec(weight=0.0, min_width=100, padding=14),
)


def _source_label(source: str, tier: str = "", origin: str = "") -> str:
    if source == "builtin":
        return tr("内置")
    if source == "managed":
        if origin == "git":
            return tr("已下载（Git）")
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
        self.setMinimumSize(_MIN_DIALOG_WIDTH, _MIN_DIALOG_HEIGHT)
        self._bypass_close_guard = False
        self._ui_state_saved = False

        self._host = get_plugin_host()
        self._installed: tuple[InstalledPluginInfo, ...] = inspect_installed_plugin_candidates(
            host=self._host
        )
        self._info_by_id: dict[str, InstalledPluginInfo] = {}
        self._rebuild_info_index()
        self._loaded_by_id = {
            item.id: item for item in self._host.loaded_plugins() if item.id
        }
        self._loaded_ids: set[str] = set(self._loaded_by_id)
        self._skipped_by_id = {
            item.plugin_id: item for item in self._host.skipped_plugins()
        }
        self._failed_by_id = {
            item.plugin_id: item for item in self._host.failed_plugins()
        }

        self._saved_disabled: set[str] = set(load_disabled_plugins())
        self._saved_preferred: dict[str, str] = dict(load_preferred_plugin_sources())
        self._saved_checked: set[tuple[str, str]] = self._compute_saved_checked()
        self._draft_checked: set[tuple[str, str]] = set(self._saved_checked)
        self._checkboxes: dict[tuple[str, str], QCheckBox] = {}
        self._row_by_key: dict[tuple[str, str], int] = {}
        self._managed_before_download: dict[str, bool] = {}

        self._remote_offers: list[RemotePluginOffer] = []
        self._catalog_requested = False
        self._catalog_loading = False
        self._busy_plugins: set[str] = set()
        self._last_tab_index = 0

        self._catalog_loaded.connect(self._on_catalog_loaded)
        self._catalog_failed.connect(self._on_catalog_failed)
        self._install_finished.connect(self._on_install_finished)
        self._install_failed.connect(self._on_install_failed)

        self._setup_ui()
        self._refresh_rows()
        self._restore_ui_state()

    def _restore_ui_state(self) -> None:
        state = load_ui_page_state(_UI_STATE_PAGE)
        size = state.get("window_size")
        if not (
            isinstance(size, list)
            and len(size) == 2
            and all(type(value) is int and value > 0 for value in size)
        ):
            return
        width, height = size
        parent = self.parentWidget()
        screen = parent.screen() if parent is not None else self.screen()
        if screen is not None:
            available = screen.availableGeometry()
            if available.width() > 0:
                width = min(width, available.width())
            if available.height() > 0:
                height = min(height, available.height())
        self.resize(max(_MIN_DIALOG_WIDTH, width), max(_MIN_DIALOG_HEIGHT, height))

    def _save_ui_state(self) -> None:
        if self._ui_state_saved:
            return
        self._ui_state_saved = True
        try:
            normal = self.normalGeometry()
            size = (
                [normal.width(), normal.height()]
                if self.isMaximized() and normal.width() > 0 and normal.height() > 0
                else [self.width(), self.height()]
            )
            update_ui_page_state(_UI_STATE_PAGE, {"window_size": size})
        except Exception as exc:  # noqa: BLE001 - 状态存不下不影响关闭
            logger.warning(f"保存插件管理窗口大小失败: {exc}")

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

        self._table = QTableWidget(len(self._installed), 7, installed_page)
        self._table.setHorizontalHeaderLabels([
            tr("启用"),
            tr("插件"),
            tr("ID"),
            tr("来源"),
            tr("版本"),
            tr("前置依赖"),
            tr("状态"),
        ])
        self._table.setSelectionMode(QAbstractItemView.SelectionMode.NoSelection)
        self._table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        vheader = self._table.verticalHeader()
        if vheader is not None:
            vheader.setVisible(False)
        configure_balanced_table_header(self._table)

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
        configure_balanced_table_header(self._store_table)
        store_layout.addWidget(self._store_table, 1)

        self._tabs.addTab(store_page, tr("插件中心"))

        # ── Tab 3: 第三方插件 ──
        self._third_party_tab = ThirdPartyPluginsTab(
            installed_lookup=lambda: self._info_by_id,
            managed_enabled_lookup=lambda pid: (pid, "managed") in self._saved_checked,
            parent=self._tabs,
        )
        self._third_party_tab.plugin_installed.connect(self._on_third_party_installed)
        self._third_party_tab.plugin_uninstalled.connect(self._on_third_party_uninstalled)
        self._tabs.addTab(self._third_party_tab, tr("第三方插件"))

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

    def _rebuild_info_index(self) -> None:
        self._info_by_id = {}
        for info in self._installed:
            self._info_by_id.setdefault(info.id, info)

    def _candidates_by_id(self) -> dict[str, list[InstalledPluginInfo]]:
        grouped: dict[str, list[InstalledPluginInfo]] = {}
        for info in self._installed:
            grouped.setdefault(info.id, []).append(info)
        return grouped

    def _default_source_for(self, plugin_id: str, entries: list[InstalledPluginInfo]) -> str:
        sources = [e.source for e in entries]
        preferred = self._saved_preferred.get(plugin_id)
        if preferred in sources:
            return preferred
        loaded = self._loaded_by_id.get(plugin_id)
        if loaded is not None and loaded.source in sources:
            return loaded.source
        return entries[0].source

    def _compute_saved_checked(self) -> set[tuple[str, str]]:
        checked: set[tuple[str, str]] = set()
        for pid, entries in self._candidates_by_id().items():
            if pid in self._saved_disabled:
                continue
            chosen = self._default_source_for(pid, entries)
            checked.add((pid, chosen))
        return checked

    def _populate_installed_table(self) -> None:
        self._table.setRowCount(len(self._installed))
        self._checkboxes.clear()
        self._row_by_key.clear()

        for row, info in enumerate(self._installed):
            key = (info.id, info.source)
            self._row_by_key[key] = row

            box = QCheckBox(self._table)
            box.setChecked(key in self._draft_checked)
            box.toggled.connect(
                lambda checked, entry_key=key: self._on_plugin_toggled(entry_key, checked)
            )
            cell = QWidget(self._table)
            cell_layout = QHBoxLayout(cell)
            cell_layout.setContentsMargins(6, 0, 6, 0)
            cell_layout.setAlignment(Qt.AlignmentFlag.AlignCenter)
            cell_layout.addWidget(box)
            self._table.setCellWidget(row, 0, cell)
            self._checkboxes[key] = box

            display_name = tr(info.name) if info.name else info.id
            self._table.setItem(row, 1, QTableWidgetItem(display_name))
            self._table.setItem(row, 2, QTableWidgetItem(info.id))

            tier = info.manifest.tier if info.manifest is not None else ""
            managed = get_managed_record(info.id) if info.source == "managed" else None
            origin = managed.origin if managed is not None else ""
            source_label = _source_label(info.source, tier, origin)
            ver_text = info.version or "0.0.0"
            source_item = QTableWidgetItem(source_label)
            if managed is not None and managed.origin == "git" and managed.git_url:
                commit_short = managed.git_commit[:8] if managed.git_commit else ""
                ref_text = managed.git_ref or tr("默认分支")
                tip = f"{managed.git_url} ({ref_text})"
                if commit_short:
                    tip = f"{tip} @ {commit_short}"
                source_item.setToolTip(tip)
            self._table.setItem(row, 3, source_item)
            self._table.setItem(row, 4, QTableWidgetItem(f"v{ver_text}"))

            req_names = [
                self._display_name(req_id) for req_id in info.requires
            ]
            req_text = "、".join(req_names) if req_names else tr("无")
            self._table.setItem(row, 5, QTableWidgetItem(req_text))
            self._table.setItem(row, 6, QTableWidgetItem(""))

    def _on_tab_changed(self, index: int) -> None:
        if index == 2 and not is_third_party_plugin_risk_accepted():
            prev = self._last_tab_index if self._last_tab_index != 2 else 0
            self._tabs.blockSignals(True)
            self._tabs.setCurrentIndex(prev)
            self._tabs.blockSignals(False)
            if not self._confirm_third_party_risk():
                return
            set_third_party_plugin_risk_accepted(True)
            self._tabs.blockSignals(True)
            self._tabs.setCurrentIndex(2)
            self._tabs.blockSignals(False)
            self._last_tab_index = 2
            self._third_party_tab.refresh_tables()
            return

        self._last_tab_index = index
        if index == 0:
            QTimer.singleShot(0, self._redistribute_installed_table)
        elif index == 1:
            if not self._catalog_requested:
                self._refresh_remote_catalog()
            else:
                QTimer.singleShot(0, self._redistribute_store_table)
        elif index == 2:
            self._third_party_tab.refresh_tables()
            QTimer.singleShot(0, self._third_party_tab._redistribute_tables)

    def _redistribute_installed_table(self) -> None:
        distribute_table_columns(self._table, _INSTALLED_TABLE_COLUMNS)

    def _redistribute_store_table(self) -> None:
        distribute_table_columns(self._store_table, _STORE_TABLE_COLUMNS)

    def _redistribute_visible_tables(self) -> None:
        idx = self._tabs.currentIndex()
        if idx == 0:
            self._redistribute_installed_table()
        elif idx == 1:
            self._redistribute_store_table()
        elif idx == 2:
            self._third_party_tab._redistribute_tables()

    def showEvent(self, event: QShowEvent | None) -> None:  # noqa: N802
        self._ui_state_saved = False
        super().showEvent(event)

    def resizeEvent(self, event: QResizeEvent | None) -> None:  # noqa: N802
        super().resizeEvent(event)
        self._redistribute_visible_tables()

    def _confirm_third_party_risk(self) -> bool:
        admin_note = (
            tr("• 管理员权限风险（当前正以管理员模式运行）：插件将直接继承完整的系统管理员权限，可修改系统文件、注册表或执行高危命令。")
            if is_running_as_admin()
            else tr("• 管理员权限风险：如果律匠以管理员身份启动，第三方插件也会同步获得完整的系统管理员权限。")
        )
        msg = tr(
            "即将开启「第三方插件」（任意 Git 仓库安装）功能，请注意以下安全风险：\n\n"
            "• 任意代码执行：第三方插件本质上是完整 Python 代码，启用后将在律匠进程内直接运行，"
            "可读写本地文件、访问网络并读取配置与业务数据。\n"
            "{admin_note}\n"
            "• 无官方审核：通过 Git 仓库安装的插件不受官方插件中心审核与签名校验。\n\n"
            "请仅添加并安装你完全信任的作者和仓库。确认要继续吗？"
        ).format(admin_note=admin_note)
        box = QMessageBox(
            QMessageBox.Icon.Warning,
            tr("第三方插件安全风险提示"),
            msg,
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel,
            self,
        )
        yes_btn = box.button(QMessageBox.StandardButton.Yes)
        cancel_btn = box.button(QMessageBox.StandardButton.Cancel)
        if yes_btn is not None:
            yes_btn.setText(tr("我已知晓风险，继续使用"))
        if cancel_btn is not None:
            cancel_btn.setText(tr("取消"))
        box.setDefaultButton(QMessageBox.StandardButton.Cancel)
        return exec_styled_message_box(box) == QMessageBox.StandardButton.Yes

    def _on_third_party_installed(self, plugin_id: str, _version: str, was_managed: bool) -> None:
        self._handle_downloaded_plugin(plugin_id, was_managed=was_managed)
        if self._catalog_requested:
            self._render_store_table()

    def _on_third_party_uninstalled(self, _plugin_id: str) -> None:
        self._reload_installed_list()
        if self._catalog_requested:
            self._render_store_table()
        if self._runtime_differs_from_saved():
            self._prompt_restart()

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
                if not sip.isdeleted(self):
                    self._catalog_failed.emit(str(exc))
                return
            if not sip.isdeleted(self):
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
            if managed is not None and managed.origin == "git":
                local_text = tr("已由第三方 Git 安装 v{ver}").format(ver=managed.version)
            elif managed is not None:
                if is_offer_update_available(managed, offer):
                    local_text = tr("已下载 v{ver}（可更新）").format(ver=managed.version)
                else:
                    local_text = tr("已下载 v{ver}").format(ver=managed.version)
            elif installed_info is not None and installed_info.source == "external_dir":
                local_text = tr("本地已有外置目录 v{ver}").format(ver=installed_info.version or "0.0.0")
            elif installed_info is not None:
                local_text = tr("本地已有 v{ver}").format(ver=installed_info.version or "0.0.0")
            else:
                local_text = tr("未下载")
            self._store_table.setItem(row, 3, QTableWidgetItem(local_text))

            actions_widget = QWidget(self._store_table)
            actions_layout = QHBoxLayout(actions_widget)
            actions_layout.setContentsMargins(4, 2, 4, 2)
            actions_layout.setSpacing(6)

            is_busy = offer.id in self._busy_plugins
            if is_busy:
                btn = QPushButton(tr("处理中…"), actions_widget)
                apply_button_style(btn, variant="neutral")
                btn.setEnabled(False)
                actions_layout.addWidget(btn)
            elif offer.tier == "member" and not lv1_ok and managed is None:
                btn = QPushButton(tr("需激活 Lv1"), actions_widget)
                apply_button_style(btn, variant="neutral")
                btn.setEnabled(False)
                btn.setToolTip(tr("请先在「设置 → 功能激活」中激活 Lv1"))
                actions_layout.addWidget(btn)
            else:
                if managed is None:
                    btn = QPushButton(tr("下载安装"), actions_widget)
                    apply_button_style(btn, variant="action")
                    btn.clicked.connect(lambda _=False, o=offer: self._start_install(o))
                    actions_layout.addWidget(btn)
                elif managed.origin == "git":
                    switch_btn = QPushButton(tr("换用插件中心版"), actions_widget)
                    apply_button_style(switch_btn, variant="action")
                    switch_btn.clicked.connect(
                        lambda _=False, o=offer: self._confirm_overwrite_git_and_install(o)
                    )
                    actions_layout.addWidget(switch_btn)
                    uninst_btn = QPushButton(tr("卸载"), actions_widget)
                    apply_button_style(uninst_btn, variant="neutral")
                    uninst_btn.clicked.connect(lambda _=False, pid=offer.id: self._uninstall_plugin(pid))
                    actions_layout.addWidget(uninst_btn)
                else:
                    if is_offer_update_available(managed, offer):
                        upd_btn = QPushButton(tr("更新"), actions_widget)
                        apply_button_style(upd_btn, variant="action")
                        upd_btn.clicked.connect(lambda _=False, o=offer: self._start_install(o))
                        actions_layout.addWidget(upd_btn)
                    uninst_btn = QPushButton(tr("卸载"), actions_widget)
                    apply_button_style(uninst_btn, variant="neutral")
                    uninst_btn.clicked.connect(lambda _=False, pid=offer.id: self._uninstall_plugin(pid))
                    actions_layout.addWidget(uninst_btn)

            self._store_table.setCellWidget(row, 4, actions_widget)
        self._redistribute_store_table()

    def _confirm_overwrite_git_and_install(self, offer: RemotePluginOffer) -> None:
        box = QMessageBox(
            QMessageBox.Icon.Warning,
            tr("替换为插件中心版本"),
            tr(
                "插件「{pid}」当前已由第三方 Git 仓库安装。\n\n"
                "是否下载插件中心版本并替换已下载槽位？"
            ).format(pid=offer.id),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel,
            self,
        )
        yes_btn = box.button(QMessageBox.StandardButton.Yes)
        cancel_btn = box.button(QMessageBox.StandardButton.Cancel)
        if yes_btn is not None:
            yes_btn.setText(tr("确认替换"))
        if cancel_btn is not None:
            cancel_btn.setText(tr("取消"))
        box.setDefaultButton(QMessageBox.StandardButton.Cancel)
        if exec_styled_message_box(box) != QMessageBox.StandardButton.Yes:
            return
        self._start_install(offer)

    def _start_install(self, offer: RemotePluginOffer) -> None:
        if offer.id in self._busy_plugins:
            return
        self._managed_before_download[offer.id] = get_managed_record(offer.id) is not None
        self._busy_plugins.add(offer.id)
        self._store_status_label.setText(tr("正在下载 {name} v{ver}…").format(name=offer.name, ver=offer.version))
        self._render_store_table()

        def _worker() -> None:
            try:
                rec = download_and_install_plugin(offer)
            except Exception as exc:  # noqa: BLE001
                if not sip.isdeleted(self):
                    self._install_failed.emit(offer.id, str(exc))
                return
            if not sip.isdeleted(self):
                self._install_finished.emit(rec.id, rec.version)

        threading.Thread(target=_worker, daemon=True, name=f"plugin-install-{offer.id}").start()

    def _handle_downloaded_plugin(self, plugin_id: str, *, was_managed: bool = False) -> None:
        """下载完成后的统一收口：默认不启用、不询问重启，由用户在「已安装」中主动勾选。"""
        self._installed = inspect_installed_plugin_candidates(host=self._host)
        self._rebuild_info_index()
        entries = self._candidates_by_id().get(plugin_id, [])
        non_managed_sources = [e.source for e in entries if e.source != "managed"]

        if not was_managed:
            if not non_managed_sources:
                # 全新下载插件：默认写入停用列表，禁止自动启动
                if plugin_id not in self._saved_disabled:
                    saved = save_disabled_plugins(self._saved_disabled | {plugin_id})
                    self._saved_disabled = set(saved)
            else:
                # 本地已有外置目录等其它来源：保持原来源优先，新下载的 managed 条目保持未勾选
                if (
                    plugin_id not in self._saved_disabled
                    and self._saved_preferred.get(plugin_id) != "managed"
                ):
                    loaded = self._loaded_by_id.get(plugin_id)
                    keep_src = (
                        loaded.source
                        if loaded is not None and loaded.source in non_managed_sources
                        else non_managed_sources[0]
                    )
                    updated_pref = dict(self._saved_preferred)
                    updated_pref[plugin_id] = keep_src
                    self._saved_preferred = dict(save_preferred_plugin_sources(updated_pref))
            self._draft_checked.discard((plugin_id, "managed"))

        self._saved_checked = self._compute_saved_checked()
        valid_keys = {(info.id, info.source) for info in self._installed}
        self._draft_checked &= valid_keys
        self._populate_installed_table()
        self._refresh_rows()

    def _on_install_finished(self, plugin_id: str, version: str) -> None:
        was_managed = self._managed_before_download.pop(plugin_id, False)
        self._busy_plugins.discard(plugin_id)
        self._handle_downloaded_plugin(plugin_id, was_managed=was_managed)
        self._render_store_table()
        if not was_managed:
            msg = tr("插件 {pid} v{ver} 已下载（默认未启用），请前往「已安装」页签勾选并保存后生效。").format(
                pid=plugin_id, ver=version
            )
        elif (plugin_id, "managed") in self._saved_checked:
            msg = tr("插件 {pid} 已更新至 v{ver}（已启用），重启律匠后生效。").format(
                pid=plugin_id, ver=version
            )
        else:
            msg = tr("插件 {pid} 已更新至 v{ver}（当前未启用），如需使用请前往「已安装」页签勾选并保存。").format(
                pid=plugin_id, ver=version
            )
        self._store_status_label.setText(msg)

    def _on_install_failed(self, plugin_id: str, error: str) -> None:
        self._managed_before_download.pop(plugin_id, None)
        self._busy_plugins.discard(plugin_id)
        self._render_store_table()
        self._store_status_label.setText(tr("下载插件 {pid} 失败：{err}").format(pid=plugin_id, err=error))
        QMessageBox.warning(self, tr("插件下载失败"), f"{plugin_id}: {error}")

    def _uninstall_plugin(self, plugin_id: str) -> None:
        if uninstall_managed_plugin(plugin_id):
            self._reload_installed_list()
            self._render_store_table()
            self._store_status_label.setText(
                tr("插件 {pid} 已卸载。").format(pid=plugin_id)
            )
            if self._runtime_differs_from_saved():
                self._prompt_restart()

    def _reload_installed_list(self) -> None:
        self._installed = inspect_installed_plugin_candidates(host=self._host)
        self._rebuild_info_index()
        self._saved_disabled = set(load_disabled_plugins())
        self._saved_preferred = dict(load_preferred_plugin_sources())
        self._saved_checked = self._compute_saved_checked()
        valid_keys = {(info.id, info.source) for info in self._installed}
        self._draft_checked &= valid_keys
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

    def _duplicate_checked_ids(self) -> list[str]:
        counts: dict[str, int] = {}
        for pid, _src in self._draft_checked:
            counts[pid] = counts.get(pid, 0) + 1
        return sorted(pid for pid, cnt in counts.items() if cnt > 1)

    def _effective_draft_disabled(self) -> set[str]:
        checked_ids = {pid for pid, _src in self._draft_checked}
        installed_ids = {info.id for info in self._installed}
        disabled = set(self._saved_disabled) - installed_ids
        disabled |= installed_ids - checked_ids
        return disabled

    def _on_plugin_toggled(self, key: tuple[str, str], checked: bool) -> None:
        plugin_id, _source = key
        if checked:
            self._draft_checked.add(key)
            auto_enabled: list[str] = []
            by_id = self._candidates_by_id()
            checked_ids = {pid for pid, _src in self._draft_checked}
            for req_id in self._transitive_requires(plugin_id):
                if req_id not in checked_ids and req_id in by_id:
                    req_src = self._default_source_for(req_id, by_id[req_id])
                    req_key = (req_id, req_src)
                    self._draft_checked.add(req_key)
                    checked_ids.add(req_id)
                    box = self._checkboxes.get(req_key)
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
            self._draft_checked.discard(key)
            self._clear_notice()
        self._refresh_rows()

    def _on_enable_all(self) -> None:
        self._draft_checked.clear()
        for pid, entries in self._candidates_by_id().items():
            chosen = self._default_source_for(pid, entries)
            self._draft_checked.add((pid, chosen))
        for key, box in self._checkboxes.items():
            box.blockSignals(True)
            box.setChecked(key in self._draft_checked)
            box.blockSignals(False)
        self._clear_notice()
        self._refresh_rows()

    def _show_notice(self, text: str) -> None:
        self._notice_label.setText(text)
        self._notice_label.show()

    def _clear_notice(self) -> None:
        self._notice_label.clear()
        self._notice_label.hide()

    def _runtime_status_text(self, info: InstalledPluginInfo) -> str:
        loaded = self._loaded_by_id.get(info.id)
        if loaded is not None:
            if loaded.source == info.source:
                return tr("已加载")
            return tr("未加载（当前运行另一来源）")
        skipped = self._skipped_by_id.get(info.id)
        if skipped is not None:
            if skipped.cause == "dependency_disabled":
                return tr("已跳过（依赖停用）")
            if skipped.cause == "entitlement":
                return tr("已跳过（需激活 Lv1）")
            return tr("已停用")
        failed = self._failed_by_id.get(info.id)
        if failed is not None:
            return tr("加载失败：{err}").format(err=failed.error)
        return tr("未加载")

    def _refresh_rows(self) -> None:
        draft_disabled = self._effective_draft_disabled()
        cascade = self._effective_cascade_reasons(draft_disabled)
        saved_cascade = self._effective_cascade_reasons(self._saved_disabled)
        dup_ids = set(self._duplicate_checked_ids())

        if dup_ids:
            dup_text = "、".join(
                f"{self._display_name(pid)} ({pid})" for pid in sorted(dup_ids)
            )
            self._show_notice(
                tr("不得同时勾选相同 ID 的插件：{ids}。同一插件只能启用一个来源，请先取消多余勾选。").format(
                    ids=dup_text
                )
            )
        elif self._notice_label.isVisible() and "不得同时勾选" in self._notice_label.text():
            self._clear_notice()

        self._save_btn.setEnabled(self._has_unsaved_changes())
        self._enable_all_btn.setEnabled(bool(draft_disabled))

        for info in self._installed:
            key = (info.id, info.source)
            row = self._row_by_key[key]
            status_item = self._table.item(row, 6)
            if status_item is None:
                continue
            runtime_text = self._runtime_status_text(info)
            notes: list[str] = []
            is_checked = key in self._draft_checked
            loaded = self._loaded_by_id.get(info.id)
            is_loaded_source = loaded is not None and loaded.source == info.source

            if info.id in dup_ids and is_checked:
                notes.append(tr("冲突：相同 ID 不可同时勾选多个来源"))
            elif info.id in cascade and is_checked:
                deps = "、".join(self._display_name(d) for d in cascade[info.id])
                notes.append(tr("依赖「{deps}」已停用，下次启动将一并跳过").format(deps=deps))
            elif not is_checked and is_loaded_source:
                notes.append(tr("下次启动生效（停用）"))
            elif is_checked and not is_loaded_source:
                if loaded is not None:
                    notes.append(tr("下次启动生效（切换为此来源）"))
                elif (
                    info.id not in cascade
                    and info.id in (self._saved_disabled | set(saved_cascade) | set(self._skipped_by_id))
                ):
                    notes.append(tr("下次启动生效（启用）"))
                elif key not in self._saved_checked:
                    notes.append(tr("待保存（启用）"))

            status_item.setText(
                f"{runtime_text} · {'；'.join(notes)}" if notes else runtime_text
            )
        self._redistribute_installed_table()

    def _has_unsaved_changes(self) -> bool:
        return self._draft_checked != self._saved_checked

    def _runtime_differs_from_saved(self) -> bool:
        saved_cascade = self._effective_cascade_reasons(self._saved_disabled)
        effective_disabled = self._saved_disabled | set(saved_cascade)
        saved_source_by_id = {pid: src for pid, src in self._saved_checked}
        installed_ids = {info.id for info in self._installed}

        for pid in installed_ids:
            loaded = self._loaded_by_id.get(pid)
            if loaded is not None:
                if pid in effective_disabled:
                    return True
                wanted_src = saved_source_by_id.get(pid)
                if wanted_src and wanted_src != loaded.source:
                    return True
            else:
                if pid in self._skipped_by_id and pid not in effective_disabled:
                    return True
                if pid not in effective_disabled and pid in saved_source_by_id:
                    return True
        return False

    def _on_save(self) -> bool:
        dup_ids = self._duplicate_checked_ids()
        if dup_ids:
            dup_text = "、".join(f"{self._display_name(pid)} ({pid})" for pid in dup_ids)
            QMessageBox.warning(
                self,
                tr("存在重复勾选的插件"),
                tr(
                    "不得同时勾选相同 ID 的插件：\n{ids}\n\n"
                    "同一个插件 ID 只能启用一个来源，请取消多余勾选后再保存。"
                ).format(ids=dup_text),
            )
            return False

        new_disabled = self._effective_draft_disabled()
        by_id = self._candidates_by_id()
        new_preferred = dict(self._saved_preferred)
        checked_source_by_id = {pid: src for pid, src in self._draft_checked}
        for pid, entries in by_id.items():
            if len(entries) >= 2 and pid in checked_source_by_id:
                new_preferred[pid] = checked_source_by_id[pid]
            else:
                new_preferred.pop(pid, None)

        saved_disabled = save_disabled_plugins(new_disabled)
        saved_preferred = save_preferred_plugin_sources(new_preferred)
        self._saved_disabled = set(saved_disabled)
        self._saved_preferred = dict(saved_preferred)
        self._saved_checked = self._compute_saved_checked()
        self._draft_checked = set(self._saved_checked)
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
        self._save_ui_state()
        super().closeEvent(event)

    def reject(self) -> None:
        if not self._confirm_discard_on_close():
            return
        self._bypass_close_guard = True
        super().reject()

    def done(self, result: int) -> None:
        # QDialog 的窗口关闭、Esc 与 accept/reject 都经由 done 收尾。
        self._save_ui_state()
        super().done(result)
