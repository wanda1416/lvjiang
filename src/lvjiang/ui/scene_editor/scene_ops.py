"""场景管理混入类 - 分组/场景 CRUD、右键菜单、Tab 排序"""

import re
from collections.abc import Callable

from loguru import logger
from PyQt6.QtCore import Qt
from PyQt6.QtGui import QAction
from PyQt6.QtWidgets import (
    QDialog,
    QDialogButtonBox,
    QFormLayout,
    QLabel,
    QLineEdit,
    QMenu,
    QMessageBox,
    QTabWidget,
    QWidget,
)

from ...core.config.resolver import get_resolver
from ...core.layout.manager import (
    delete_scene_across_all_layouts,
)
from ...core.scene.registry import (
    get_group_name,
    get_registry,
    get_scene_name,
    reload_scene_registry,
)
from ...i18n import tr, tr_label
from ..widgets.button_styles import apply_dialog_button_box_style
from ._host import _SceneEditorMixinBase
from .scene_tab import SceneTab
from .tab_add_bar import InlineAddTabWidget
from .task_package_ops import bind_package_scope

# key 格式校验：小写字母开头，仅含小写字母/数字/下划线
_RE_KEY = re.compile(r"^[a-z][a-z0-9_]*$")


class _SceneTabPlaceholder(QWidget):
    """只占一个 Tab 位置；真正编辑器在用户首次访问时才构建。"""

    def __init__(self, scene_key: str):
        super().__init__()
        self.scene_key = scene_key


class _SceneGroupTabWidget(InlineAddTabWidget):
    """携带稳定分组身份的二级 Tab 容器。"""

    def __init__(
        self, group_key: str, tooltip: str,
        on_click: Callable[[], None],
    ):
        super().__init__(tooltip, on_click)
        self.group_key = group_key


class SceneOpsMixin(_SceneEditorMixinBase):
    """场景/分组管理混入类

    依赖主类提供:
        _group_tab_widget, _group_tabs, _tabs,
        _current_layout, _status_bar,
        _apply_layout_to_tabs(), _set_dirty()
    """

    # ─── Tab 重建 ────────────────────────────────────────

    def _on_reload_scenes(self):
        """失效定义缓存并从磁盘重建；未保存改动必须由用户先处理。"""
        if self._dirty_scenes:
            QMessageBox.information(
                self, tr("请先处理未保存的改动"),
                tr("以下场景有未保存的改动，请先手动保存或放弃改动，再点击刷新。")
                + "\n\n" + self._get_dirty_scene_names(),
            )
            return
        scene_key = self._get_current_scene_key()
        layout_key = (
            self._current_layout.key if self._current_layout is not None
            else self._layout_combo.currentData() or "")
        try:
            resolver = get_resolver()
            if resolver.track_content:
                from ...core.config.content import rebuild_content
                rebuild_content(resolver)
            resolver.reset_edit_baselines()
            reload_scene_registry()
            # 必须先读定义再读坐标，否则新增区域会被旧定义当作孤儿过滤。
            layout = self._manager.load_layout(layout_key) if layout_key else None
        except Exception as exc:
            logger.exception("重载场景失败")
            QMessageBox.warning(self, tr("重载失败"), str(exc))
            return

        self._mark_all_scenes_clean()
        self._img_cache.clear()
        self._loaded_scenes.clear()
        self._scene_layout_paths.clear()
        self._current_layout = layout
        self._rebuild_group_tabs()
        self._select_scene(scene_key)
        self._apply_layout_to_tabs()
        self._update_ui_state()
        self._update_info_label()
        self._result_text.clear()
        self._status_bar.showMessage(tr("已从磁盘重载全部场景及当前布局"))
        logger.info("已重载全部场景定义及当前编辑布局: {}", layout_key)

    def _rebuild_group_tabs(self):
        """重建分组 Tab（一级 Tab）"""
        self._group_tab_widget.blockSignals(True)
        old_widgets = [
            self._group_tab_widget.widget(index)
            for index in range(self._group_tab_widget.count())]
        self._group_tab_widget.clear()
        for widget in old_widgets:
            widget.deleteLater()
        self._group_tabs.clear()
        self._tabs.clear()
        registry = get_registry()
        for group_key, group_name in registry.get_groups():
            scene_tab_widget = _SceneGroupTabWidget(
                group_key,
                tr("在当前分组下新建场景"),
                lambda _checked=False, gk=group_key: self._on_new_scene(gk),
            )
            scene_tab_widget.setMovable(True)
            scene_tab_widget.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
            scene_tab_widget.customContextMenuRequested.connect(
                lambda pos, gk=group_key: self._on_scene_tab_context_menu(pos, gk)
            )
            scene_tab_widget.tabBar().tabMoved.connect(
                lambda from_idx, to_idx, gk=group_key: self._on_scene_tab_moved(from_idx, to_idx, gk)
            )
            scene_tab_widget.currentChanged.connect(self._on_scene_tab_changed)
            self._group_tabs[group_key] = scene_tab_widget
            idx = self._group_tab_widget.addTab(scene_tab_widget, group_name)
            self._group_tab_widget.setTabToolTip(idx, group_key)
            # 构建该分组下的场景 Tab
            self._rebuild_scene_tabs(group_key)
        self._group_tab_widget.blockSignals(False)

    def _rebuild_scene_tabs(self, group_key: str):
        """只重建场景标题；重量级 SceneTab 在首次访问时创建。"""
        scene_tab_widget = self._group_tabs.get(group_key)
        if scene_tab_widget is None:
            return
        scene_tab_widget.blockSignals(True)
        scene_tab_widget.clear()
        registry = get_registry()
        for scene_key in registry.get_group_scenes(group_key):
            scene_name = get_scene_name(scene_key)
            placeholder = _SceneTabPlaceholder(scene_key)
            idx = scene_tab_widget.addTab(placeholder, scene_name)
            scene_tab_widget.setTabToolTip(idx, scene_key)
        scene_tab_widget.blockSignals(False)

    def _ensure_scene_tab_loaded(self, scene_key: str) -> SceneTab | None:
        """首次访问场景时用真正的 SceneTab 原位替换轻量占位页。"""
        if not scene_key:
            return None
        loaded = self._tabs.get(scene_key)
        if loaded is not None:
            return loaded

        location = self._find_scene_tab(scene_key)
        if location is None:
            return None
        _group_key, scene_tab_widget, index = location
        old_widget = scene_tab_widget.widget(index)
        title = scene_tab_widget.tabText(index)
        tooltip = scene_tab_widget.tabToolTip(index)

        tab = SceneTab(scene_key)
        tab.on_item_migrated = self._on_item_migrated
        if hasattr(self, '_pending_tab_split'):
            ps = self._pending_tab_split
            if isinstance(ps, list) and len(ps) == 2 and all(s > 0 for s in ps):
                tab._splitter.setSizes([int(s) for s in ps])

        signals_blocked = scene_tab_widget.blockSignals(True)
        scene_tab_widget.removeTab(index)
        scene_tab_widget.insertTab(index, tab, title)
        scene_tab_widget.setTabToolTip(index, tooltip)
        scene_tab_widget.setCurrentIndex(index)
        scene_tab_widget.blockSignals(signals_blocked)
        if old_widget is not None:
            old_widget.deleteLater()

        self._tabs[scene_key] = tab
        self._bind_scene_tab(scene_key, tab)
        return tab

    # ─── 当前场景辅助 ────────────────────────────────────

    def _find_scene_tab(
            self, scene_key: str) -> tuple[str, QTabWidget, int] | None:
        """按控件携带的 scene_key 定位 Tab，不依赖 registry 的位置顺序。"""
        for group_key, tab_widget in self._group_tabs.items():
            for index in range(tab_widget.count()):
                if getattr(tab_widget.widget(index), "scene_key", "") == scene_key:
                    return group_key, tab_widget, index
        return None

    def _get_current_scene_key(self) -> str:
        """获取当前激活的场景 key"""
        scene_tab_widget = self._group_tab_widget.currentWidget()
        if not isinstance(scene_tab_widget, QTabWidget):
            return ""
        widget = scene_tab_widget.currentWidget()
        return getattr(widget, "scene_key", "")

    def _select_scene(self, scene_key: str):
        """重建 Tab 后将选中态定位到指定场景（一级分组 + 二级场景）

        直接按控件携带的稳定身份定位，不要求 Tab 与 registry 顺序同步。
        """
        if not scene_key:
            return
        location = self._find_scene_tab(scene_key)
        if location is None:
            return
        _group_key, scene_tab_widget, scene_idx = location
        group_idx = self._group_tab_widget.indexOf(scene_tab_widget)
        self._group_tab_widget.setCurrentIndex(group_idx)
        scene_tab_widget.setCurrentIndex(scene_idx)

    # ─── 场景 CRUD ────────────────────────────────────────

    def _confirm_structure_change(self, action: str) -> bool:
        """重建场景 Tab 前处理未保存的布局编辑。"""
        return self._confirm_discard_changes(action)

    def _on_new_scene(self, group_key: str):
        """新建场景：弹窗输入 key 和 name，创建到指定分组"""
        dialog = QDialog(self)  # type: ignore[arg-type]
        dialog.setWindowTitle(tr("新建场景"))
        form = QFormLayout(dialog)
        hint = QLabel(tr("创建所有布局共用的场景定义；网格位置和行列数在布局绑定时设置。"))
        hint.setWordWrap(True)
        form.addRow(hint)
        key_edit = QLineEdit()
        key_edit.setPlaceholderText(tr("英文，如 my_scene"))
        form.addRow(tr_label('场景 Key'), key_edit)
        error_label = QLabel()
        error_label.setProperty("tone", "danger")
        error_label.hide()
        form.addRow("", error_label)
        name_edit = QLineEdit()
        name_edit.setPlaceholderText(tr("中文名称"))
        form.addRow(tr_label('场景名称'), name_edit)
        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel
        )
        apply_dialog_button_box_style(buttons)
        form.addRow(buttons)

        # 实时校验：非空 + key 格式 + key 重复
        ok_btn = buttons.button(QDialogButtonBox.StandardButton.Ok)
        registry = get_registry()
        def _validate():
            k = key_edit.text().strip()
            n = name_edit.text().strip()
            if not k:
                ok_btn.setEnabled(False)
                error_label.hide()
                return
            if not _RE_KEY.fullmatch(k):
                ok_btn.setEnabled(False)
                error_label.setText(tr("key 必须以小写字母开头，仅含小写字母/数字/下划线"))
                error_label.show()
                return
            if registry.get_scene(k) is not None:
                ok_btn.setEnabled(False)
                error_label.setText(f"场景 Key 已存在: {k}")
                error_label.show()
                return
            if not n:
                ok_btn.setEnabled(False)
                error_label.hide()
                return
            ok_btn.setEnabled(True)
            error_label.hide()
        key_edit.textChanged.connect(_validate)
        name_edit.textChanged.connect(_validate)
        _validate()

        buttons.accepted.connect(dialog.accept)
        buttons.rejected.connect(dialog.reject)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return
        key = key_edit.text().strip()
        name = name_edit.text().strip()
        if not self._confirm_structure_change(tr("新建场景")):
            return
        registry = get_registry()
        try:
            registry.create_scene(key, name, group_key=group_key)
        except ValueError as e:
            QMessageBox.warning(self, tr("创建失败"), str(e))  # type: ignore[arg-type]
            return
        registry.save_group_config()
        reload_scene_registry()
        self._rebuild_group_tabs()
        self._apply_layout_to_tabs()
        self._select_scene(key)
        self._status_bar.showMessage(f"已创建场景: {name}")

    # ─── 分组管理 ────────────────────────────────────────

    def _on_new_group(self):
        """创建分组：弹窗输入 key 和 name"""
        dialog = QDialog(self)
        dialog.setWindowTitle(tr("新建分组"))
        form = QFormLayout(dialog)
        key_edit = QLineEdit()
        key_edit.setPlaceholderText(tr("英文，如 my_group"))
        form.addRow(tr_label('分组 Key'), key_edit)
        error_label = QLabel()
        error_label.setProperty("tone", "danger")
        error_label.hide()
        form.addRow("", error_label)
        name_edit = QLineEdit()
        name_edit.setPlaceholderText(tr("中文名称"))
        form.addRow(tr_label('分组名称'), name_edit)
        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel
        )
        apply_dialog_button_box_style(buttons)
        form.addRow(buttons)
        # 实时校验：格式 + key 重复
        ok_btn = buttons.button(QDialogButtonBox.StandardButton.Ok)
        registry = get_registry()
        def _validate():
            k = key_edit.text().strip()
            n = name_edit.text().strip()
            if not k:
                ok_btn.setEnabled(False)
                error_label.hide()
                return
            if not _RE_KEY.fullmatch(k):
                ok_btn.setEnabled(False)
                error_label.setText(tr("key 必须以小写字母开头，仅含小写字母/数字/下划线"))
                error_label.show()
                return
            if k in {gk for gk, _ in registry.get_groups()}:
                ok_btn.setEnabled(False)
                error_label.setText(f"分组 Key 已存在: {k}")
                error_label.show()
                return
            if not n:
                ok_btn.setEnabled(False)
                error_label.hide()
                return
            ok_btn.setEnabled(True)
            error_label.hide()
        key_edit.textChanged.connect(_validate)
        name_edit.textChanged.connect(_validate)
        _validate()
        buttons.accepted.connect(dialog.accept)
        buttons.rejected.connect(dialog.reject)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return
        key = key_edit.text().strip()
        name = name_edit.text().strip()
        if not self._confirm_structure_change(tr("新建分组")):
            return
        registry = get_registry()
        try:
            registry.create_group(key, name)
        except ValueError as e:
            QMessageBox.warning(self, tr("创建失败"), str(e))
            return
        registry.save_group_config()
        reload_scene_registry()
        self._rebuild_group_tabs()
        self._apply_layout_to_tabs()
        self._status_bar.showMessage(f"已创建分组: {name}")

    def _do_rename_group(self, group_key: str):
        """重命名分组（支持修改 key 和名称）"""
        old_name = get_group_name(group_key)
        dialog = QDialog(self)  # type: ignore[arg-type]
        form = QFormLayout(dialog)
        key_edit = QLineEdit(group_key)
        form.addRow(tr_label('分组 Key'), key_edit)
        name_edit = QLineEdit(old_name)
        form.addRow(tr_label('分组名称'), name_edit)
        error_label = QLabel("")
        error_label.setStyleSheet("color: red;")
        error_label.hide()
        form.addRow(error_label)
        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel
        )
        apply_dialog_button_box_style(buttons)
        form.addRow(buttons)
        ok_btn = buttons.button(QDialogButtonBox.StandardButton.Ok)
        registry = get_registry()
        existing_keys = {gk for gk, _ in registry.get_groups()}

        def _validate():
            k = key_edit.text().strip()
            n = name_edit.text().strip()
            if not n:
                error_label.hide()
                ok_btn.setEnabled(False)
                return
            if not _RE_KEY.fullmatch(k):
                error_label.setText(tr("key 必须以小写字母开头，仅含小写字母/数字/下划线"))
                error_label.show()
                ok_btn.setEnabled(False)
                return
            if k != group_key and k in existing_keys:
                error_label.setText(f"key 已存在: {k}")
                error_label.show()
                ok_btn.setEnabled(False)
                return
            error_label.hide()
            ok_btn.setEnabled(True)

        key_edit.textChanged.connect(_validate)
        name_edit.textChanged.connect(_validate)
        _validate()
        buttons.accepted.connect(dialog.accept)
        buttons.rejected.connect(dialog.reject)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return
        new_key = key_edit.text().strip()
        new_name = name_edit.text().strip()
        if not self._confirm_structure_change(tr("重命名分组")):
            return
        key_changed = new_key != group_key
        try:
            if key_changed:
                registry.rename_group_key(group_key, new_key, new_name)
            else:
                registry.rename_group(group_key, new_name)
        except ValueError as e:
            QMessageBox.warning(self, tr("重命名失败"), str(e))  # type: ignore[arg-type]
            return
        registry.save_group_config()
        reload_scene_registry()
        self._rebuild_group_tabs()
        self._apply_layout_to_tabs()
        msg = f"已重命名分组: {new_name}"
        if key_changed:
            msg += f" (key: {group_key} → {new_key})"
        self._status_bar.showMessage(msg)

    def _do_delete_group(self, group_key: str):
        """删除空分组"""
        group_name = get_group_name(group_key)
        reply = QMessageBox.question(
            self, tr("确认删除"),  # type: ignore[arg-type]
            f"确定要删除分组「{group_name}」({group_key}) 吗？",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
        )
        if reply != QMessageBox.StandardButton.Yes:
            return
        if not self._confirm_structure_change(tr("删除分组")):
            return
        registry = get_registry()
        try:
            registry.delete_group(group_key)
            registry.save_group_config()
            reload_scene_registry()
            self._rebuild_group_tabs()
            # 重建会销毁并重新创建全部 SceneTab。必须重新下发布局数据并
            # 清空截图懒加载状态，否则新 Tab 会被旧的 _loaded_scenes
            # 误判为已经加载过截图。
            self._apply_layout_to_tabs()
            # 选中第一个分组第一个场景，触发截图加载
            registry = get_registry()
            for first_group_key, _ in registry.get_groups():
                first_scenes = registry.get_group_scenes(first_group_key)
                if first_scenes:
                    self._select_scene(first_scenes[0])
                    break
            self._status_bar.showMessage(f"已删除分组: {group_name} ({group_key})")
        except ValueError as e:
            QMessageBox.warning(self, tr("删除失败"), str(e))  # type: ignore[arg-type]

    # ─── 分组 Tab 右键菜单 ────────────────────────────────

    def _on_group_tab_context_menu(self, pos):
        """分组 Tab 右键菜单：新建 / 重命名 / 删除"""
        bar = self._group_tab_widget.tabBar()
        # 页面（画布）的右键事件会冒泡到 Tab 容器，只有展示列那一行才算。
        if pos.y() > bar.geometry().bottom():
            return
        tab_index = bar.tabAt(pos)
        group_key = ""
        if tab_index >= 0:
            group_key = getattr(
                self._group_tab_widget.widget(tab_index), "group_key", "")
        menu = QMenu(self)  # type: ignore[arg-type]
        rename_action: QAction | None = None
        delete_action: QAction | None = None
        if group_key:
            rename_action = menu.addAction(tr("重命名分组"))
            delete_action = menu.addAction(tr("删除分组"))
            # 非空分组不允许删除
            if len(get_registry().get_groups()) <= 1:
                delete_action.setEnabled(False)
                delete_action.setToolTip(tr("至少需要保留一个场景分组"))
            elif get_registry().get_group_scenes(group_key):
                delete_action.setEnabled(False)
                delete_action.setToolTip(tr("分组非空，无法删除"))
            menu.addSeparator()
        new_action = menu.addAction(tr("新建分组"))
        action = menu.exec(self._group_tab_widget.mapToGlobal(pos))
        if action is None:
            return
        if action == new_action:
            self._on_new_group()
        elif action == rename_action:
            self._do_rename_group(group_key)
        elif action == delete_action:
            self._do_delete_group(group_key)

    def _on_group_tab_moved(self, from_index: int, to_index: int):
        """分组 Tab 拖拽排序后保存新顺序"""
        new_order = []
        for i in range(self._group_tab_widget.count()):
            widget = self._group_tab_widget.widget(i)
            # 查找对应的 group_key
            for gk, tw in self._group_tabs.items():
                if tw is widget:
                    new_order.append(gk)
                    break
        registry = get_registry()
        registry.reorder_groups(new_order)
        registry.save_group_config()
        reload_scene_registry()
        logger.info(f"分组顺序已更新: {new_order}")

    def _on_group_tab_changed(self, index: int):
        """分组 Tab 切换：按需创建当前场景编辑器并加载底图。"""
        scene_key = self._get_current_scene_key()
        self._ensure_scene_tab_loaded(scene_key)
        self._ensure_tab_image(scene_key)
        self._update_info_label()

    # ─── 场景 Tab 右键菜单 ────────────────────────────────

    def _on_scene_tab_context_menu(self, pos, group_key: str):
        """场景 Tab 右键菜单：新建 / 重命名 / 删除 / 更改分组"""
        scene_tab_widget = self._group_tabs.get(group_key)
        if scene_tab_widget is None:
            return
        bar = scene_tab_widget.tabBar()
        if bar is None or pos.y() > bar.geometry().bottom():
            return
        tab_index = bar.tabAt(pos)
        scene_key = ""
        if tab_index >= 0:
            scene_key = getattr(
                scene_tab_widget.widget(tab_index), "scene_key", "")
        menu = QMenu(self)  # type: ignore[call-overload]
        rename_action: QAction | None = None
        delete_action: QAction | None = None
        if scene_key:
            rename_action = menu.addAction(tr("重命名"))
            delete_action = menu.addAction(tr("删除"))
            resolver = get_resolver()
            protected = (
                not resolver.is_dev_mode()
                and resolver.is_system_entity(_scene_entity_rel(resolver, scene_key))
            )
            if protected:
                if delete_action is not None:
                    delete_action.setEnabled(False)
                    delete_action.setToolTip(tr("系统场景不可删除"))
                if rename_action is not None:
                    rename_action.setToolTip(
                        tr("系统场景只能修改显示名称，不能修改 key"))
            # 更改分组子菜单
            move_menu = menu.addMenu(tr("更改分组"))
            if move_menu is not None:
                if protected:
                    move_menu.setEnabled(False)
                    move_act = move_menu.menuAction()
                    if move_act is not None:
                        move_act.setToolTip(tr("系统场景不可更改分组"))
                else:
                    registry = get_registry()
                    current_group = registry.get_scene_group(scene_key)
                    for gk, gn in registry.get_groups():
                        if gk != current_group:
                            move_action = move_menu.addAction(gn)
                            if move_action is not None:
                                move_action.setData(gk)
            menu.addSeparator()
        new_action = menu.addAction(tr("新建场景"))
        action = menu.exec(scene_tab_widget.mapToGlobal(pos))
        if action is None:
            return
        if action == new_action:
            self._on_new_scene(group_key)
        elif action == rename_action:
            self._do_rename_scene(scene_key)
        elif action == delete_action:
            self._do_delete_scene(scene_key)
        elif action is not None and action.data() is not None:
            target_group = action.data()
            if target_group:
                self._do_move_scene_group(scene_key, target_group)

    def _do_move_scene_group(self, scene_key: str, target_group: str):
        """移动场景到其他分组"""
        if not self._confirm_structure_change(tr("移动场景")):
            return
        registry = get_registry()
        try:
            # 迁移（场景文件 + 坐标目录 + _meta.json）在同一个变更批次内完成，
            # 这里不再补写 save_group_config：重复写同一份 _meta 只会多触发
            # 一次内容索引重建与注册表重载。
            registry.move_scene_to_group(scene_key, target_group)
        except (ValueError, PermissionError) as e:
            QMessageBox.warning(self, tr("移动失败"), str(e))  # type: ignore[arg-type]
            return
        reload_scene_registry()
        self._rebuild_group_tabs()
        self._apply_layout_to_tabs()
        self._select_scene(scene_key)
        target_name = get_group_name(target_group)
        scene_name = get_scene_name(scene_key)
        self._status_bar.showMessage(f"已移动场景「{scene_name}」到分组「{target_name}」")

    def _do_rename_scene(self, scene_key: str):
        """重命名场景（支持修改 key 和名称）"""
        old_name = get_scene_name(scene_key)
        dialog = QDialog(self)  # type: ignore[arg-type]
        dialog.setWindowTitle(tr("重命名场景"))
        form = QFormLayout(dialog)
        key_edit = QLineEdit(scene_key)
        resolver = get_resolver()
        protected = (
            not resolver.is_dev_mode()
            and resolver.is_system_entity(_scene_entity_rel(resolver, scene_key))
        )
        if protected:
            key_edit.setEnabled(False)
            key_edit.setToolTip(tr("系统场景不能修改 key"))
        form.addRow(tr_label('场景 Key'), key_edit)
        name_edit = QLineEdit(old_name)
        form.addRow(tr_label('场景名称'), name_edit)
        error_label = QLabel("")
        error_label.setStyleSheet("color: red;")
        error_label.hide()
        form.addRow(error_label)
        buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Ok | QDialogButtonBox.StandardButton.Cancel
        )
        apply_dialog_button_box_style(buttons)
        form.addRow(buttons)
        ok_btn = buttons.button(QDialogButtonBox.StandardButton.Ok)
        registry = get_registry()
        existing_keys = set(registry.all_scene_keys())

        def _validate():
            k = key_edit.text().strip()
            n = name_edit.text().strip()
            if not n:
                error_label.hide()
                ok_btn.setEnabled(False)
                return
            if not _RE_KEY.fullmatch(k):
                error_label.setText(tr("key 必须以小写字母开头，仅含小写字母/数字/下划线"))
                error_label.show()
                ok_btn.setEnabled(False)
                return
            if k != scene_key and k in existing_keys:
                error_label.setText(f"key 已存在: {k}")
                error_label.show()
                ok_btn.setEnabled(False)
                return
            error_label.hide()
            ok_btn.setEnabled(True)

        key_edit.textChanged.connect(_validate)
        name_edit.textChanged.connect(_validate)
        _validate()
        buttons.accepted.connect(dialog.accept)
        buttons.rejected.connect(dialog.reject)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return
        new_key = key_edit.text().strip()
        new_name = name_edit.text().strip()
        if not self._confirm_structure_change(tr("重命名场景")):
            return
        key_changed = new_key != scene_key
        try:
            registry.rename_scene(scene_key, new_key, new_name)
        except (ValueError, PermissionError) as e:
            QMessageBox.warning(self, tr("重命名失败"), str(e))  # type: ignore[arg-type]
            return
        registry.save_group_config()
        # 布局坐标文件与截图已在 registry.rename_scene 里级联改名（那里才
        # 知道场景改名前所在的分组）；这里只负责刷新已打开布局的 scene 映射。
        if key_changed:
            if self._current_layout:
                reloaded = self._manager.load_layout(self._current_layout.key)
                if reloaded:
                    self._current_layout = reloaded
        reload_scene_registry()
        self._rebuild_group_tabs()
        self._apply_layout_to_tabs()
        self._select_scene(new_key)
        msg = f"已重命名场景: {new_name}"
        if key_changed:
            msg += f" (key: {scene_key} → {new_key})"
        self._status_bar.showMessage(msg)

    def _do_delete_scene(self, scene_key: str):
        """删除场景（二次确认）"""
        scene_name = get_scene_name(scene_key)
        reply = QMessageBox.question(
            self, tr("确认删除"),  # type: ignore[arg-type]
            f"确定要删除场景「{scene_name}」({scene_key}) 吗？\n"
            f"这将同时删除场景定义、所有布局标注和截图，且不可恢复。",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
        )
        if reply != QMessageBox.StandardButton.Yes:
            return
        if not self._confirm_structure_change(tr("删除场景")):
            return
        registry = get_registry()
        # 删除前记录同分组相邻场景，供删除后定位
        group_key = registry.get_scene_group(scene_key)
        siblings = registry.get_group_scenes(group_key) if group_key else []
        pos = siblings.index(scene_key) if scene_key in siblings else -1
        try:
            registry.delete_scene(scene_key)
        except (ValueError, PermissionError) as e:
            QMessageBox.warning(self, tr("删除失败"), str(e))  # type: ignore[arg-type]
            return
        registry.save_group_config()
        delete_scene_across_all_layouts(scene_key)
        reload_scene_registry()
        self._rebuild_group_tabs()
        self._apply_layout_to_tabs()
        # 定位到相邻场景（优先同位置，否则末尾）
        remaining = [s for s in siblings if s != scene_key]
        if remaining and pos >= 0:
            self._select_scene(remaining[min(pos, len(remaining) - 1)])
        self._status_bar.showMessage(f"已删除场景: {scene_name}")

    def _on_scene_tab_moved(self, from_index: int, to_index: int, group_key: str):
        """场景 Tab 拖拽排序后保存新顺序"""
        scene_tab_widget = self._group_tabs.get(group_key)
        if scene_tab_widget is None:
            return
        new_order = []
        for i in range(scene_tab_widget.count()):
            widget = scene_tab_widget.widget(i)
            scene_key = getattr(widget, "scene_key", "")
            if scene_key:
                new_order.append(scene_key)
        # 合并所有分组的顺序
        registry = get_registry()
        all_order = []
        for gk, _ in registry.get_groups():
            if gk == group_key:
                all_order.extend(new_order)
            else:
                all_order.extend(registry.get_group_scenes(gk))
        registry.save_scene_order(all_order)
        reload_scene_registry()
        logger.info(f"分组 {group_key} 场景顺序已更新: {new_order}")


def _scene_entity_rel(resolver, scene_key: str) -> str:
    """场景定义文件路径：目录即归属，取注册表当前分组。"""
    from ...core.scene.config import scene_rel
    from ...core.scene.registry import get_scene_group
    group = get_scene_group(scene_key)
    return scene_rel(group, scene_key) if group else f"scenes/{scene_key}.yaml"


bind_package_scope(SceneOpsMixin)
