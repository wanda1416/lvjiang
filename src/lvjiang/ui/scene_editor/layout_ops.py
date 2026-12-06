"""布局管理混入类 - 布局 CRUD、下拉框、UI 状态"""

from loguru import logger
from PyQt6.QtWidgets import (
    QCheckBox,
    QDialog,
    QDoubleSpinBox,
    QFormLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPushButton,
    QVBoxLayout,
)

from ...core.config.resolver import (
    LAYER_LOCAL,
    LAYER_SYSTEM,
    EntityOrigin,
    get_resolver,
    load_available_envs,
)
from ...core.layout.config import (
    DEFAULT_ASPECT_TOLERANCE,
    MAX_ASPECT_TOLERANCE,
    load_layout_doc,
    parse_aspect_ratio,
    save_layout_doc,
)
from ...core.layout.key_validation import validate_layout_activation_keys
from ...core.layout.manager import (
    copy_screenshots,
    delete_screenshots,
    scene_layout_rels,
)
from ...core.layout.models import Layout
from ...core.scene.registry import get_registry
from ...i18n import tr
from ..widgets.button_styles import apply_button_style, fit_button_width
from ..widgets.combo_box import AutoWidthComboBox, ComboWidthMode
from ._host import _SceneEditorMixinBase
from .task_package_ops import bind_package_scope


class LayoutOpsMixin(_SceneEditorMixinBase):
    """布局管理混入类

    依赖主类提供:
        _manager, _current_layout, _tabs, _layout_combo, _status_bar,
        _btn_save, _btn_discard, _btn_save_as, _btn_delete, _dirty_scenes,
        _set_dirty(), _mark_all_scenes_clean(), _get_dirty_scene_names(),
        _apply_layout_to_tabs(), _clear_all_tabs(), _update_ui_state(),
        _refresh_loaded_subscene_contents()
    """

    # ─── 名称校验 ─────────────────────────────────────────

    def _prompt_layout_identity(self, title: str) -> tuple[str, str] | None:
        """输入稳定布局 key 和展示名称。"""
        dialog = QDialog(self)  # type: ignore[arg-type]
        dialog.setWindowTitle(title)
        layout = QVBoxLayout(dialog)
        form = QFormLayout()
        key_input = QLineEdit()
        key_input.setPlaceholderText("desktop_custom")
        key_input.setToolTip(tr("以小写字母开头，仅支持小写字母、数字和下划线，创建后不可修改"))
        name_input = QLineEdit()
        name_input.setPlaceholderText(tr("例如：我的投屏布局"))
        form.addRow(tr("布局 key"), key_input)
        form.addRow(tr("布局名称"), name_input)
        layout.addLayout(form)
        buttons = QHBoxLayout()
        ok_button = QPushButton(tr("确定"))
        cancel_button = QPushButton(tr("取消"))
        apply_button_style(ok_button)
        apply_button_style(cancel_button, variant="neutral")
        fit_button_width(ok_button, cancel_button)
        buttons.addStretch()
        buttons.addWidget(ok_button)
        buttons.addWidget(cancel_button)
        layout.addLayout(buttons)
        ok_button.clicked.connect(dialog.accept)
        cancel_button.clicked.connect(dialog.reject)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return None
        key, name = key_input.text().strip(), name_input.text().strip()
        if not key or not name:
            QMessageBox.warning(
                self, tr("输入不完整"),  # type: ignore[arg-type]
                tr("布局 key 和布局名称都不能为空"),
            )
            return None
        return key, name

    def _on_edit_layout_info(self):
        """编辑当前布局的清单信息：名称、描述、适配环境、画布尺寸要求。

        直接改 layouts.yaml，不走 save_layout：那条路径是「保存场景坐标」，会按
        内存布局重建条目，清空 aspect 这类声明反而要靠它保留旧值，语义正好相反。
        """
        layout = self._current_layout
        if layout is None:
            return
        doc = load_layout_doc()
        entry = (doc.get("layouts") or {}).get(layout.key)
        if not isinstance(entry, dict):
            QMessageBox.warning(
                self, tr("无法编辑"),  # type: ignore[arg-type]
                tr("布局清单里找不到当前布局，请先保存布局"))
            return

        dialog = QDialog(self)  # type: ignore[arg-type]
        dialog.setWindowTitle(tr("布局信息"))
        box = QVBoxLayout(dialog)
        form = QFormLayout()
        name_input = QLineEdit(str(entry.get("name") or ""))
        desc_input = QLineEdit(str(entry.get("desc") or ""))
        desc_input.setPlaceholderText(tr("一句话说明这个布局用在什么画面上"))
        desc_input.setToolTip(tr("显示在主界面布局下拉旁，过长会放不下"))
        env_combo = AutoWidthComboBox(width_mode=ComboWidthMode.FULL)
        env_combo.addItem(tr("不限"), "")
        for env_key, env_display in load_available_envs():
            env_combo.addItem(env_display or env_key, env_key)
        current_env = str(entry.get("env") or "").strip()
        if current_env and env_combo.findData(current_env) < 0:
            # 清单里的值已不在 app.yaml envs 里（环境被删或改名）时照样列出来，
            # 否则一打开对话框就等于替用户改了这项配置。
            env_combo.addItem(current_env, current_env)
        if current_env:
            env_combo.setCurrentIndex(env_combo.findData(current_env))
        env_combo.setToolTip(tr(
            "这个布局适配哪种运行环境。只供消费方过滤布局（如手机下发只列安卓"
            "布局），不参与运行期的 env() 判定；留空表示任何环境都可选。"))
        extends_name = str(entry.get("extends") or "")
        aspect_input = QLineEdit(str(entry.get("aspect") or ""))
        aspect_input.setPlaceholderText(tr("例如 20:9 或 2.22，留空表示不校验"))
        aspect_input.setToolTip(tr(
            "画布裁剪后应有的宽高比。启动任务前会按它校验目标窗口/设备，"
            "不符合就拒绝执行——形态错配不会报错，只会让坐标整体偏移。"))
        tolerance_input = QDoubleSpinBox()
        tolerance_input.setDecimals(2)
        tolerance_input.setSingleStep(0.1)
        tolerance_input.setSuffix(" %")
        tolerance_input.setRange(0.01, MAX_ASPECT_TOLERANCE * 100)
        tolerance_input.setValue(float(entry.get(
            "aspect_tolerance", DEFAULT_ASPECT_TOLERANCE)) * 100)
        tolerance_input.setToolTip(tr("允许的相对误差，默认 0.5%"))
        form.addRow(tr("布局名称"), name_input)
        form.addRow(tr("描述"), desc_input)
        form.addRow(tr("适配环境"), env_combo)
        form.addRow(tr("画布尺寸"), aspect_input)
        form.addRow(tr("允许误差"), tolerance_input)
        box.addLayout(form)
        hint = tr("布局 key「{key}」创建后不可修改。").format(key=layout.key)
        if extends_name:
            hint += tr("别名布局的「适配环境」留空时跟随根布局「{parent}」。").format(
                parent=extends_name)
        hint_label = QLabel(hint)
        hint_label.setWordWrap(True)
        hint_label.setStyleSheet("color: palette(mid);")
        box.addWidget(hint_label)

        buttons = QHBoxLayout()
        ok_button = QPushButton(tr("确定"))
        cancel_button = QPushButton(tr("取消"))
        apply_button_style(ok_button)
        apply_button_style(cancel_button, variant="neutral")
        fit_button_width(ok_button, cancel_button)
        buttons.addStretch()
        buttons.addWidget(ok_button)
        buttons.addWidget(cancel_button)
        box.addLayout(buttons)
        # 表单只有自然宽度，描述/环境/尺寸这类单行输入挤得连常用值都看不全；
        # 按内容自然宽度翻倍，随字体和语言变化，不写死像素。
        dialog.setMinimumWidth(dialog.sizeHint().width() * 2)
        ok_button.clicked.connect(dialog.accept)
        cancel_button.clicked.connect(dialog.reject)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return

        name = name_input.text().strip()
        if not name:
            QMessageBox.warning(
                self, tr("输入不完整"), tr("布局名称不能为空"))  # type: ignore[arg-type]
            return
        aspect = aspect_input.text().strip()
        try:
            parse_aspect_ratio(aspect)
        except ValueError as exc:
            QMessageBox.warning(
                self, tr("画布尺寸无效"), str(exc))  # type: ignore[arg-type]
            return

        entry["name"] = name
        if desc_input.text().strip():
            entry["desc"] = desc_input.text().strip()
        else:
            entry.pop("desc", None)
        env = str(env_combo.currentData() or "").strip()
        if env:
            entry["env"] = env
        else:
            # 留空即「不限环境」，不留下空字符串键
            entry.pop("env", None)
        if aspect:
            entry["aspect"] = aspect
            entry["aspect_tolerance"] = round(tolerance_input.value() / 100, 5)
        else:
            # 尺寸要求取消了，容差留着没有意义
            entry.pop("aspect", None)
            entry.pop("aspect_tolerance", None)
        try:
            save_layout_doc(doc)
        except ValueError as exc:
            QMessageBox.warning(
                self, tr("保存失败"), str(exc))  # type: ignore[arg-type]
            return
        reloaded = self._manager.load_layout(layout.key)
        if reloaded is not None:
            reloaded.regions = layout.regions
            reloaded.points = layout.points
            reloaded.arrows = layout.arrows
            reloaded.panels = layout.panels
            reloaded.crop_canvases = layout.crop_canvases
            reloaded.subscene_refs = layout.subscene_refs
            reloaded.canvas = layout.canvas
            self._current_layout = reloaded
        self._refresh_combo()
        idx = self._layout_combo.findData(layout.key)
        if idx >= 0:
            self._layout_combo.blockSignals(True)
            self._layout_combo.setCurrentIndex(idx)
            self._layout_combo.blockSignals(False)
        self._update_ui_state()
        self._status_bar.showMessage(tr("布局信息已保存"))

    def _validate_layout_keys_for_save(self, layout: Layout) -> bool:
        """保存前向用户展示具体的非法按键绑定。"""
        try:
            validate_layout_activation_keys(layout)
        except ValueError as exc:
            QMessageBox.warning(
                self, tr("保存失败"), str(exc),  # type: ignore[arg-type]
            )
            self._status_bar.showMessage(str(exc))
            return False
        return True

    # ─── 下拉框 + UI 状态 ─────────────────────────────────

    def _refresh_combo(self):
        """刷新下拉框，保持当前选中"""
        current = self._layout_combo.currentData()
        self._layout_combo.blockSignals(True)
        self._layout_combo.clear()
        for entry in self._manager.list_layout_entries():
            self._layout_combo.addItem(entry.name, entry.key)
        idx = self._layout_combo.findData(current)
        if idx >= 0:
            self._layout_combo.setCurrentIndex(idx)
        self._layout_combo.blockSignals(False)

    def _update_ui_state(self):
        """统一刷新所有 UI 状态：下拉框、按钮可用性、继承标识"""
        self._refresh_combo()
        active = self._manager.get_active_layout_key()
        has_layout = self._current_layout is not None
        self._btn_save.setEnabled(has_layout)
        self._btn_discard.setEnabled(has_layout and bool(self._dirty_scenes))
        self._btn_save_as.setEnabled(has_layout)
        is_active = has_layout and self._current_layout.key == active
        is_system = bool(
            has_layout
            and not get_resolver().is_dev_mode()
            and self._manager.is_system_layout(self._current_layout.key)
        )
        can_delete = has_layout and not is_active and not is_system
        self._btn_delete.setEnabled(can_delete)
        if is_system:
            self._btn_delete.setToolTip(tr("系统布局不可删除；不使用时切换到其他布局即可"))
        elif is_active:
            self._btn_delete.setToolTip(tr("当前激活布局不可删除"))
        else:
            self._btn_delete.setToolTip("")

        # 更新继承标识
        if hasattr(self, "_inherit_label"):
            if has_layout and self._manager.is_alias_layout(self._current_layout.key):
                # 获取父布局名称
                resolver = get_resolver()
                merged = load_layout_doc(resolver)
                entry = merged.get("layouts", {}).get(self._current_layout.key) or {}
                parent = entry.get("extends", "")
                if parent:
                    self._inherit_label.setText(
                        f"布局继承自：{self._manager.get_layout_name(parent)}")
                    self._inherit_label.show()
                else:
                    self._inherit_label.hide()
            else:
                self._inherit_label.hide()

    def _system_save_overrides(
            self, layout_name: str,
            written: set[str]) -> dict[str, EntityOrigin]:
        """返回开发模式写入 system 后仍在生效的更高优先级副本。

        同时覆盖 local 影子这一种情况，并经批量路径入口只解析一次
        ``layouts.yaml``。用户模式写入 local，本身就是最高优先级，无需提示。
        """
        resolver = get_resolver()
        if not resolver.is_dev_mode() or not written:
            return {}
        paths = scene_layout_rels(layout_name, sorted(written))
        result = {}
        for scene_key, rel_path in paths.items():
            origin = resolver.describe_entity(rel_path)
            if origin.layer and origin.layer != LAYER_SYSTEM:
                result[scene_key] = origin
        return result

    def _sync_loaded_tabs_to_current_layout(self) -> None:
        """把已创建编辑器里的最新数据合并回完整 Layout 快照。"""
        if self._current_layout is None:
            return
        current_tab = self._current_scene_tab() or next(
            iter(self._tabs.values()), None)
        if current_tab is not None:
            scene = get_registry().get_scene(current_tab.scene_key)
            if scene and scene.is_subscene:
                self._current_layout.set_scene_crop_canvas(
                    current_tab.scene_key, current_tab.get_canvas_config())
            else:
                self._current_layout.set_canvas(current_tab.get_canvas_config())
        for scene_key, tab in self._tabs.items():
            self._current_layout.set_scene_regions(scene_key, tab.get_regions())
            self._current_layout.set_scene_points(scene_key, tab.get_points())
            self._current_layout.set_scene_arrows(scene_key, tab.get_arrows())
            self._current_layout.set_scene_panels(scene_key, tab.get_panels())
            self._current_layout.set_scene_subscene_refs(
                scene_key, tab.get_subscene_refs())
            scene = get_registry().get_scene(scene_key)
            if scene and scene.is_subscene:
                self._current_layout.set_scene_crop_canvas(
                    scene_key, tab.get_canvas_config())
        # 父场景画布持有子场景实体的只读投影。Layout 快照更新后必须同步
        # 重建，否则已加载的父页会一直绘制首次进入时的旧坐标。
        self._refresh_loaded_scene_references()
        self._refresh_loaded_subscene_contents()

    def _clone_current_layout(self, key: str, name: str) -> Layout | None:
        """克隆当前完整布局；未访问场景继续来自内存中的 Layout 快照。"""
        if self._current_layout is None:
            return None
        self._sync_loaded_tabs_to_current_layout()
        clone = Layout.from_dict(key, self._current_layout.to_dict(), name=name)
        clone.desc = self._current_layout.desc
        return clone

    def _confirm_discard_changes(self, action: str) -> bool:
        """存在未保存修改时弹窗确认

        Returns:
            True 表示可以继续（已保存或用户选择放弃），False 表示取消操作
        """
        if not self._dirty_scenes:
            return True
        dirty_names = self._get_dirty_scene_names()
        msg = f"当前布局存在未保存的修改，{action}将丢失这些修改。\n是否先保存？"
        if dirty_names:
            msg += f"\n\n当前有如下场景发生变更：{dirty_names}"
        reply = QMessageBox.question(
            self, tr("未保存的修改"), msg,  # type: ignore[arg-type]
            QMessageBox.StandardButton.Save
            | QMessageBox.StandardButton.Discard
            | QMessageBox.StandardButton.Cancel,
            QMessageBox.StandardButton.Save,
        )
        if reply == QMessageBox.StandardButton.Save:
            self._on_save_layout()
            return not self._dirty_scenes  # 保存成功后 dirty_scenes 已清空
        return reply == QMessageBox.StandardButton.Discard

    def _on_combo_changed(self, index: int):
        """下拉框切换时加载对应布局到画布（不激活），切换前检查未保存修改"""
        key = self._layout_combo.currentData()
        name = self._layout_combo.currentText()
        if not key:
            return
        if (self._current_layout is not None
                and key != self._current_layout.key
                and not self._confirm_discard_changes(f"切换到布局「{name}」")):
            # 取消：回退下拉框到当前布局，不触发重入
            self._layout_combo.blockSignals(True)
            idx = self._layout_combo.findData(self._current_layout.key)
            if idx >= 0:
                self._layout_combo.setCurrentIndex(idx)
            self._layout_combo.blockSignals(False)
            return
        layout = self._manager.load_layout(key)
        if layout is None:
            return
        self._current_layout = layout
        self._apply_layout_to_tabs()
        self._update_ui_state()
        self._status_bar.showMessage(f"已加载布局「{name}」到画布")

    def _auto_load_active(self, initial_layout_key: str = ""):
        """加载调用方传入的初始布局；未传入时才回退到全局活动布局。"""
        self._refresh_combo()
        key = initial_layout_key or self._manager.get_active_layout_key()
        idx = self._layout_combo.findData(key) if key else -1
        # 防御失效的 session 选择或配置刷新竞态：下拉已有有效布局时，
        # 首次打开必须真正加载一项，不能只在界面上看似选中了第一项。
        if idx < 0 and self._layout_combo.count():
            idx = 0
            key = self._layout_combo.itemData(idx)
        if idx >= 0 and key:
            # 下面会显式加载一次；这里若放行 currentIndexChanged，非首项
            # 的激活布局会先经 _on_combo_changed 加载一遍，再重复加载。
            self._layout_combo.blockSignals(True)
            self._layout_combo.setCurrentIndex(idx)
            self._layout_combo.blockSignals(False)
            layout = self._manager.load_layout(key)
            if layout:
                self._current_layout = layout
                self._apply_layout_to_tabs()
        self._update_ui_state()

    # ─── 布局 CRUD ────────────────────────────────────────

    def _on_new_layout(self):
        """新建空布局并切换到画布（不自动激活），先检查未保存修改"""
        if not self._confirm_discard_changes(tr("新建布局")):
            return
        identity = self._prompt_layout_identity(tr("新建布局"))
        if identity is None:
            return
        key, name = identity
        try:
            layout = self._manager.new_layout(key, name, activate=False)
        except ValueError as e:
            QMessageBox.warning(self, tr("新建失败"), str(e))
            return
        self._current_layout = layout
        self._apply_layout_to_tabs()
        self._refresh_combo()
        idx = self._layout_combo.findData(key)
        if idx >= 0:
            self._layout_combo.setCurrentIndex(idx)
        self._update_ui_state()
        self._status_bar.showMessage(f"已新建布局「{name}」")

    def _on_save_layout(self):
        """从所有 Tab 收集数据，增量写入变更的场景文件"""
        if self._current_layout is None:
            self._status_bar.showMessage(tr("没有已加载的布局"))
            return
        key = self._current_layout.key
        name = self._current_layout.name
        self._sync_loaded_tabs_to_current_layout()
        if not self._validate_layout_keys_for_save(self._current_layout):
            return
        try:
            for tab in self._tabs.values():
                tab.write_pending_templates()
        except (OSError, ValueError) as exc:
            QMessageBox.warning(
                self, tr("保存布局失败"),
                tr("模板文件写入失败，布局尚未保存：{error}").format(
                    error=exc))
            return
        # 增量写盘：只写变更的场景文件。
        #
        # 恒传集合，**不能在没有脏场景时传 None** —— save_layout 的 None 是
        # 「全量写盘」语义（供新建/另存为用）。保存按钮不受 dirty 状态控制，
        # 于是"什么都没改、随手点一下保存"会把该布局的全部场景写一遍；
        # 用户模式下那就是给每个场景生成 local 影子，而实体文件是整文件
        # 影子（local 有就完全顶掉系统与在线下发，不合并），等于一次点击
        # 把整个布局永久冻住。
        changed = set(self._data_dirty_scenes)
        if not self._manager.save_layout(
                self._current_layout,
                changed_scenes=changed):
            reason = self._manager.last_save_error or tr("请检查日志")
            self._status_bar.showMessage(tr("保存布局「{name}」失败：{reason}").format(name=name, reason=reason))
            return
        self._update_ui_state()
        total_r = sum(len(items) for items in self._current_layout.regions.values())
        total_p = sum(len(items) for items in self._current_layout.points.values())
        total_a = sum(len(items) for items in self._current_layout.arrows.values())
        total_pn = sum(len(items) for items in self._current_layout.panels.values())
        # changed 恒为集合；空集表示没有场景需要写盘（画布/描述等布局级
        # 改动仍会经 layouts.yaml 落盘），不再是"全部"的意思。
        saved_info = f"{len(changed)} 个场景" if changed else tr("无场景改动")
        overrides = self._system_save_overrides(key, changed)
        if overrides:
            local_scenes = [key for key, origin in overrides.items()
                            if origin.layer == LAYER_LOCAL]
            reasons = []
            if local_scenes:
                reasons.append(tr("{scenes} 仍由本地副本生效，请先还原本地覆盖")
                               .format(scenes="、".join(local_scenes)))
            self._status_bar.showMessage(tr(
                "已保存布局「{name}」到系统层，但尚未生效：{reasons}"
            ).format(name=name, reasons="；".join(reasons)))
        else:
            self._status_bar.showMessage(
                f"已保存布局「{name}」（{saved_info}），"
                f"共 {total_r} 个区域 / {total_p} 个坐标 / {total_a} 个方向 / {total_pn} 个面板"
            )
        self._mark_all_scenes_clean()
        template_delete_errors = []
        for tab in self._tabs.values():
            try:
                tab.delete_pending_templates()
            except (OSError, ValueError) as exc:
                template_delete_errors.append(str(exc))
        for tab in self._tabs.values():
            tab.clear_pending_template_writes()
        if template_delete_errors:
            QMessageBox.warning(
                self, tr("模板截图删除失败"),
                tr("布局已保存，但以下模板截图未能删除：\n{errors}").format(
                    errors="\n".join(template_delete_errors)),
            )
        # 显式版本提升随保存落盘，标识要跟着刷新。
        for tab in self._tabs.values():
            tab._refresh_version_info()
        logger.info(
            f"布局已保存: {name} ({saved_info}), "
            f"{total_r} 区域 / {total_p} 坐标 / {total_a} 方向 / {total_pn} 面板"
        )

    def _on_discard_layout_changes(self):
        """丢弃当前布局的全部未保存改动并重新载入磁盘快照。"""
        if self._current_layout is None:
            self._status_bar.showMessage(tr("没有已加载的布局"))
            return
        if not self._dirty_scenes:
            self._status_bar.showMessage(tr("当前布局没有未保存的改动"))
            return

        key = self._current_layout.key
        name = self._current_layout.name
        dirty_names = self._get_dirty_scene_names()
        detail = (
            tr("\n\n当前有如下场景发生变更：{names}").format(
                names=dirty_names)
            if dirty_names else ""
        )
        reply = QMessageBox.question(
            self, tr("放弃未保存改动"),  # type: ignore[arg-type]
            tr("确定恢复布局「{name}」最近一次保存的状态吗？"
               "\n所有未保存的布局标定、模板截取和版本调整都会丢失。"
               ).format(name=name) + detail,
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if reply != QMessageBox.StandardButton.Yes:
            return

        # 先读取持久化快照；加载失败时保留当前内存数据与待写模板，避免
        # “放弃”操作反而造成无法恢复的数据丢失。
        layout = self._manager.load_layout(key)
        if layout is None:
            QMessageBox.warning(
                self, tr("放弃改动失败"),
                tr("无法重新加载布局「{name}」，当前改动仍保留。")
                .format(name=name),
            )
            return
        for tab in self._tabs.values():
            tab.clear_pending_templates()
        self._current_layout = layout
        self._apply_layout_to_tabs()
        self._update_ui_state()
        self._status_bar.showMessage(
            tr("已放弃布局「{name}」的全部未保存改动").format(name=name))

    def _on_save_as_layout(self):
        """另存为新 key 和新名称，可选继承当前布局。"""
        if self._current_layout is None:
            self._status_bar.showMessage(tr("没有已加载的布局"))
            return
        # 别名布局禁止另存为
        if self._manager.is_alias_layout(self._current_layout.key):
            QMessageBox.warning(
                self, tr("另存为失败"),
                tr("别名布局禁止另存为，请使用原布局另存或者新建布局。"),
            )
            return

        # 自定义对话框：key + 名称 + 继承复选框
        dialog = QDialog(self)
        dialog.setWindowTitle(tr("另存为"))
        layout = QVBoxLayout(dialog)
        form = QFormLayout()
        key_input = QLineEdit()
        key_input.setPlaceholderText("desktop_custom")
        key_input.setToolTip(tr("以小写字母开头，仅支持小写字母、数字和下划线，创建后不可修改"))
        name_input = QLineEdit()
        name_input.setPlaceholderText(tr("例如：我的投屏布局"))
        form.addRow(tr("布局 key"), key_input)
        form.addRow(tr("布局名称"), name_input)
        layout.addLayout(form)

        inherit_checkbox = QCheckBox(f"继承自当前布局「{self._current_layout.name}」")
        inherit_checkbox.setToolTip(
            "勾选后创建别名布局：仅保存画布配置，场景数据继承自根布局。\n"
            "取消勾选则创建独立副本（包含所有场景数据）。"
        )
        layout.addWidget(inherit_checkbox)

        button_layout = QHBoxLayout()
        ok_button = QPushButton(tr("确定"))
        cancel_button = QPushButton(tr("取消"))
        apply_button_style(ok_button)
        apply_button_style(cancel_button, variant="neutral")
        fit_button_width(ok_button, cancel_button)
        button_layout.addWidget(ok_button)
        button_layout.addWidget(cancel_button)
        layout.addLayout(button_layout)

        ok_button.clicked.connect(dialog.accept)
        cancel_button.clicked.connect(dialog.reject)

        if dialog.exec() != QDialog.DialogCode.Accepted:
            return

        key = key_input.text().strip()
        name = name_input.text().strip()
        if not key or not name:
            QMessageBox.warning(
                self, tr("输入不完整"),
                tr("布局 key 和布局名称都不能为空"),
            )
            return
        try:
            self._manager.validate_new_identity(key, name)
        except ValueError as exc:
            QMessageBox.warning(self, tr("另存为失败"), str(exc))
            return

        inherit = inherit_checkbox.isChecked()

        if inherit:
            # 创建别名布局
            current_tab = self._current_scene_tab() or next(iter(self._tabs.values()), None)
            canvas = (
                current_tab.get_canvas_config()
                if current_tab is not None
                else self._current_layout.get_canvas()
            )
            extends_key = self._current_layout.key
            extends_display_name = self._current_layout.name
            # 如果当前是别名，继承目标必须是根布局
            if self._manager.is_alias_layout(extends_key):
                QMessageBox.warning(
                    self, tr("继承失败"),
                    f"当前布局「{self._current_layout.name}」是别名布局，不能作为继承目标。\n"
                    f"请切换到根布局后再试。",
                )
                return
            new_layout = self._manager.create_alias_layout(
                key, name, extends_key, canvas)
            if new_layout is None:
                QMessageBox.warning(self, tr("创建失败"), tr("别名布局创建失败，请检查日志。"))
                return
            self._current_layout = new_layout
            self._refresh_combo()
            idx = self._layout_combo.findData(key)
            if idx >= 0:
                self._layout_combo.setCurrentIndex(idx)
            self._update_ui_state()
            self._status_bar.showMessage(
                f"已创建别名布局「{name}」（继承自「{extends_display_name}」）")
            logger.info(
                f"别名布局已创建: {name} ({key}, extends {extends_key})")
        else:
            # 正常另存为：独立副本
            # 未访问过的场景没有 SceneTab，但完整数据始终保留在当前 Layout。
            # 从它克隆，不能只复制已创建的控件，否则另存为会静默丢场景。
            temp = self._clone_current_layout(key, name)
            if temp is None:
                return
            if not self._validate_layout_keys_for_save(temp):
                return
            if not self._manager.save_layout(temp):
                QMessageBox.warning(self, tr("另存为失败"),
                                    self._manager.last_save_error or tr("布局写入失败，请检查日志。"))
                return
            copy_screenshots(self._current_layout.key, key)
            self._current_layout = temp
            self._refresh_combo()
            idx = self._layout_combo.findData(key)
            if idx >= 0:
                self._layout_combo.setCurrentIndex(idx)
            self._update_ui_state()
            total = sum(len(r) for r in temp.regions.values())
            self._status_bar.showMessage(f"已另存为布局「{name}」，共 {total} 个区域")
            self._mark_all_scenes_clean()
            logger.info(f"布局已另存为: {name}, {total} 个区域")

    def _on_delete_layout(self):
        """删除当前下拉框选中的布局（激活的不可删除）"""
        if self._current_layout is None:
            return
        active = self._manager.get_active_layout_key()
        key = self._current_layout.key
        name = self._current_layout.name
        if key == active:
            self._status_bar.showMessage(tr("激活布局不可删除"))
            return
        reply = QMessageBox.question(
            self, tr("确认删除"),
            f"确定要删除布局「{name}」吗？此操作不可恢复。",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
        )
        if reply != QMessageBox.StandardButton.Yes:
            return
        if self._manager.delete_layout(key):
            delete_screenshots(key)
            self._current_layout = None
            self._clear_all_tabs()
            if active:
                layout = self._manager.load_layout(active)
                if layout:
                    self._current_layout = layout
                    self._apply_layout_to_tabs()
            self._layout_combo.blockSignals(True)
            self._refresh_combo()
            idx = self._layout_combo.findData(active) if active else -1
            if idx >= 0:
                self._layout_combo.setCurrentIndex(idx)
            self._layout_combo.blockSignals(False)
            self._update_ui_state()
            active_name = self._manager.get_layout_name(active) if active else ""
            self._status_bar.showMessage(
                f"已删除布局「{name}」，已切换到「{active_name}」")
        else:
            self._status_bar.showMessage(
                f"删除失败：布局「{name}」不存在或被别名布局引用")


bind_package_scope(LayoutOpsMixin)
