"""档案总览单元格编辑与数据写入 Mix-in

ProfileCellEditingMixin: 双击编辑、右键菜单增量、自定义增量、覆写、
note 编辑、历史记录、值解析。
"""

from __future__ import annotations

import math
from dataclasses import replace
from typing import TYPE_CHECKING, Callable

from loguru import logger
from PyQt6.QtCore import QObject, QRunnable, QThreadPool, pyqtSignal
from PyQt6.QtWidgets import (
    QInputDialog,
    QMessageBox,
    QTableWidget,
    QTableWidgetItem,
)

from ...core.profile.models import (
    MODEL_NOTE,
    MODEL_QUOTA,
    MODEL_REGEN,
    MODEL_STOCK,
    KeyDef,
    QuotaKeyDef,
    RegenKeyDef,
    StepDef,
    StockKeyDef,
    format_sync_label,
)
from ...core.profile.periods import quota_current_value
from ...core.profile.regen import (
    compute_regen_entry,
    is_realtime_regen,
)
from ...core.profile.repository import db_read_index
from ...core.profile.rows import Entry
from ...core.profile.schema import get_profile_config
from ...core.profile.service import EXPECT_ABSENT, _ExpectAbsent
from ...core.profile.store import get_groups
from ...errors import log_failure
from ...i18n import tr, tr_label
from .cell_formatting import (
    ENTRY_SNAPSHOT_ROLE,
    apply_cell_style,
    format_profile_cell,
    locked_sync_targets,
)
from .dialogs import HistoryDialog, HistoryScope, ask_value_dialog, format_number_text

if TYPE_CHECKING:
    from .tab import ProfileOverviewTable, ProfileTab

# 哨兵值：表示解析失败
_PARSE_ERROR = object()


class _WriteSignals(QObject):
    completed = pyqtSignal(object)


class _ProfileWrite(QRunnable):
    def __init__(self, operation: Callable[[], object]):
        super().__init__()
        self.operation = operation
        self.signals = _WriteSignals()

    def run(self) -> None:
        error = None
        try:
            self.operation()
        except Exception as exc:  # noqa: BLE001 - UI 在线程结束后处理写入错误
            error = exc
        self.signals.completed.emit(error)


def _write_profile(owner, operation: Callable[[], object], completed: Callable) -> None:
    """同步子链可能从其他 key 到达，不能只检查当前 key 的开关。"""
    config = get_profile_config()
    if not any(kd.change_script and kd.change_script_sync for kd in config.get_all_keys()):
        error = None
        try:
            operation()
        except Exception as exc:  # noqa: BLE001
            error = exc
        completed(error)
        return
    worker = _ProfileWrite(operation)
    workers = getattr(owner, '_profile_writes', None)
    if workers is None:
        workers = owner._profile_writes = set()
        owner._profile_write_pool = QThreadPool(owner)
        owner._profile_write_pool.setMaxThreadCount(1)
    workers.add(worker)
    def finish(error):
        workers.discard(worker)
        completed(error)
    worker.signals.completed.connect(finish)
    owner._profile_write_pool.start(worker)


def _is_continuous_regen(kd) -> bool:
    return isinstance(kd, RegenKeyDef) and is_realtime_regen(kd)


def _current_regen_value(entry: Entry | None, kd: RegenKeyDef) -> float:
    return compute_regen_entry(entry, kd).value


class ProfileCellEditingMixin:
    """档案总览单元格编辑与数据写入 Mix-in。

    依赖主类的 ``self._tables`` / ``self._loading`` / ``self._editing_cap_cell``
    属性以及 ``_refresh_group`` / ``_get_current_group_name`` 方法。
    """

    def _displayed_column_keys(self: ProfileTab, group_name: str) -> list[str]:  # type: ignore[misc]
        """返回当前表格列顺序，兼容不含列管理 mix-in 的轻量宿主。"""
        visible = getattr(self, "_visible_column_keys", None)
        if isinstance(visible, dict) and group_name in visible:
            return list(visible[group_name])
        return list(get_groups().get(group_name, {}).get("columns", []))

    # ─── 单元格事件与编辑 ──────────────────────────────────────

    def _on_cell_double_clicked(self: ProfileTab, row: int, col: int, group_name: str):  # type: ignore[misc]
        """单元格双击：把 /cap 后缀剥掉再进入编辑，让用户编辑的是值本身

        取"纯值"的办法是拿同一个 formatter 再跑一遍、只把 show_cap 关掉，
        而不是对显示文本做 ``split("/")``：

        - 按 split 只能靠"文本里有没有 /"来猜，note 存的是自由文本，
          一条「甲/乙」备注会被截成「甲」，编辑一下就把内容改没了；
        - formatter 是显示文本的唯一来源，关掉 show_cap 得到的就是它
          去掉后缀后的样子，两者天然对齐，不会漏也不会多剥。

        原来的实现还只认 regen / quota 两种模型，stock 和 note 同样会显示
        X/Y 却没被剥离——note 因为写入侧不做数值解析，直接把「2/7」整个当
        文本存了回去，值就此损坏（本次修复的起因）。
        """
        if self._loading:
            return
        table = self._tables.get(group_name)
        # 合计行不是用户：双击它只会拿「总和」当用户名去读 profile。
        if not table or table.is_totals_row(row):
            return

        from ...core.profile import get_profile_config
        config = get_profile_config()
        column_keys = self._displayed_column_keys(group_name)
        # 第 0 列是用户名，数据列从 1 开始——与 _on_item_changed 保持同一套
        # 下标换算。这里原本写的是 column_keys[col]，取到的是右边一列的
        # KeyDef，剥离与否按错误的列判断（第 0 列还会拿第一个 key 去套
        # 用户名那格）。
        if col < 1 or col - 1 >= len(column_keys):
            return

        kd = config.get_key(column_keys[col - 1])
        if not kd:
            return
        if not (kd.show_cap and kd.cap is not None):
            return  # 不会显示 /cap，没有要剥的东西

        model_type = config.get_model_type(column_keys[col - 1]) or ""

        item = table.item(row, col)
        if not item:
            return
        name_item = table.item(row, 0)
        if not name_item:
            return

        user_data = self._load_user_data(name_item.text())
        plain, _style = format_profile_cell(
            replace(kd, show_cap=False), model_type, user_data)
        if item.text() == plain:
            return
        self._editing_cap_cell = True
        item.setText(plain)
        self._editing_cap_cell = False

    def _on_item_changed(self: ProfileTab, item: QTableWidgetItem, group_name: str):  # type: ignore[misc]
        """单元格编辑完成后回写到 profile 节点"""
        if self._loading or self._editing_cap_cell:
            return

        row = item.row()
        col = item.column()
        table = self._tables.get(group_name)
        # 合计行只读，但程序化 setText 同样会走这条回写路径。
        if table is None or item.tableWidget() is not table or table.is_totals_row(row):
            return

        from ...core.profile import get_profile_config
        config = get_profile_config()

        column_keys = self._displayed_column_keys(group_name)
        # 第 0 列是用户名，数据列从 1 开始
        if col < 1 or col - 1 >= len(column_keys):
            return

        key_str = column_keys[col - 1]
        kd = config.get_key(key_str)
        if not kd:
            return

        model_type = config.get_model_type(key_str) or ""

        name_item = table.item(row, 0)
        if not name_item:
            return
        user_name = name_item.text()

        raw_value = item.text()

        # ── note 模型：直接写入文本，不走数值管线 ──
        if model_type == MODEL_NOTE:
            from ...core.profile.service import profile_action
            def complete_note(error):
                if error:
                    log_failure(f"{user_name} {key_str} 备注写入失败", error)
                    QMessageBox.warning(self, tr("保存失败"), tr("回写用户数据失败:\n{e}").format(e=error))
                if group_name in self._tables:
                    self._refresh_group(group_name, self._tables[group_name])
            # 快照取自渲染那一刻的条目；别人已经改过就报冲突，而不是静默覆盖。
            snapshot = item.data(ENTRY_SNAPSHOT_ROLE)
            expected = snapshot if isinstance(snapshot, Entry) else EXPECT_ABSENT
            _write_profile(self, lambda: profile_action(
                user_name, key_str,
                model_type=model_type,
                set_value=raw_value,
                source="",
                expected_entry=expected, use_cas=True,
            ), complete_note)
            return

        parsed_value = _parse_value(raw_value, model_type, kd)
        if parsed_value is _PARSE_ERROR:
            self._loading = True
            user_data = self._load_user_data(user_name)
            text, style = format_profile_cell(kd, model_type, user_data)
            item.setText(text)
            apply_cell_style(item, style)
            self._loading = False
            return

        # 读取当前值，计算 delta，走 action 路径（触发 sync）
        profile_data = db_read_index(user_name)
        entry = (profile_data.get(model_type) or {}).get(key_str)
        current_value = (entry.value if entry else 0) or 0
        if model_type == MODEL_REGEN and isinstance(kd, RegenKeyDef):
            current_value = _current_regen_value(entry, kd)
        elif model_type == MODEL_QUOTA:
            # 与单元格显示同一个口径：跨周期后当前值是 0，本次输入的 delta
            # 必须从 0 起算；CAS 用的仍是库里那一行原始快照。
            current_value = quota_current_value(entry, kd)

        # 空白单元格表示没有记录，但引擎读到的同样是 0。用户显式输入 0 是要求
        # 留下「明确为零」的记录，不能当成同值无操作丢掉；只有清空输入才放弃。
        missing_entry_write = not entry and raw_value.strip() != ""

        delta = parsed_value - current_value
        force_target_write = (
            model_type == MODEL_REGEN
            and _is_continuous_regen(kd)
            and abs(parsed_value - math.floor(parsed_value)) > 1e-9
        )
        if delta == 0 and not missing_entry_write:
            return

        # Cell 编辑路径根据变动方向选择对应词表（增加→来源，减少→用途）
        if delta > 0:
            cell_source = kd.sources[0] if kd.sources else ""
        else:
            cell_source = kd.uses[0] if kd.uses else ""

        self._adjust_value(
            user_name, model_type, key_str, kd, current_value, delta,
            trigger_sync=True, source=cell_source,
            expected_entry=entry if entry is not None else EXPECT_ABSENT,
            regen_progress_source="target",
            force_write=force_target_write,
            missing_entry=missing_entry_write,
            set_value=parsed_value,
        )

    def _on_cell_context_menu(self: ProfileTab, pos, group_name: str, table: ProfileOverviewTable):  # type: ignore[misc]
        """右键菜单：快速增量数值"""
        from PyQt6.QtWidgets import QMenu

        item = table.itemAt(pos)
        if not item:
            return
        # 合计行没有对应的用户，菜单里的增量操作会写到一个叫「总和」的用户上。
        if table.is_totals_row(item.row()):
            return

        row = item.row()
        col = item.column()

        from ...core.profile import get_profile_config
        config = get_profile_config()

        column_keys = self._displayed_column_keys(group_name)
        # 第 0 列是用户名，数据列从 1 开始
        if col < 1 or col - 1 >= len(column_keys):
            return

        key_str = column_keys[col - 1]
        kd = config.get_key(key_str)
        if not kd:
            return

        model_type = config.get_model_type(key_str) or ""

        name_item = table.item(row, 0)
        if not name_item:
            return
        user_name = name_item.text()

        # 获取当前值（从 DB 读取；quota 跨周期按派生值 0 起算，regen 实时推算）
        profile_data = db_read_index(user_name)
        entry = (profile_data.get(model_type) or {}).get(key_str)
        current_value = (entry.value if entry is not None else None)
        if current_value is None:
            current_value = 0
        if model_type == MODEL_REGEN and isinstance(kd, RegenKeyDef):
            current_value = _current_regen_value(entry, kd)
        elif model_type == MODEL_QUOTA:
            current_value = quota_current_value(entry, kd)
        expected_entry = entry if entry is not None else EXPECT_ABSENT
        is_locked = bool(entry.locked) if entry is not None else False

        # 构建菜单
        menu = QMenu(self)
        menu.setTitle(f"{kd.label} ({user_name})")

        def lock_action() -> None:
            """在「查看历史记录」上方插入锁定/解锁入口"""
            action = menu.addAction(tr("解锁") if is_locked else tr("锁定"))
            if action:
                action.triggered.connect(
                    lambda: self._toggle_profile_lock(
                        user_name, model_type, key_str, kd.label, is_locked)
                )

        # 锁定条目：只剩"为什么是空白"的说明、解绑与该 key 的历史，不再提供
        # 任何编辑入口——引擎这边也拒绝写入，菜单里留着只会自相矛盾。
        if is_locked:
            hint = menu.addAction(tr("当前用户已锁定"))
            if hint:
                hint.setEnabled(False)
            menu.addSeparator()
            lock_action()
            action_history = menu.addAction(tr("查看历史记录"))
            if action_history:
                action_history.triggered.connect(
                    lambda: self._show_history_dialog(
                        user_name, model_type, key_str, kd.label)
                )
            viewport = table.viewport()
            if viewport:
                menu.exec(viewport.mapToGlobal(pos))
            return

        # 满值锁定：同步目标达上限且本项未取消该设置时，所有写入入口一并禁用。
        # 单元格既然显示成 —，右键却还能做增量就自相矛盾；只保留只读的历史入口。
        capped_targets = locked_sync_targets(kd, profile_data)
        if capped_targets:
            targets_text = "、".join(
                format_sync_label(target.key) for target in capped_targets)
            for message in (
                tr("同步目标 {targets} 已达上限").format(targets=targets_text),
                tr("取消本项「满值锁定」后可继续记录，增量不再写入已满目标"),
            ):
                action_hint = menu.addAction(message)
                if action_hint:
                    action_hint.setEnabled(False)
            menu.addSeparator()
            lock_action()
            action_history = menu.addAction(tr("查看历史记录"))
            if action_history:
                action_history.triggered.connect(
                    lambda: self._show_history_dialog(
                        user_name, model_type, key_str, kd.label)
                )
            viewport = table.viewport()
            if viewport:
                menu.exec(viewport.mapToGlobal(pos))
            return

        # note 模型：提供文本编辑选项
        if model_type == MODEL_NOTE:
            action_edit = menu.addAction(tr("编辑文本..."))
            if action_edit:
                current_text = (
                    expected_entry.value_text
                    if isinstance(expected_entry, Entry) else "")
                action_edit.triggered.connect(
                    lambda: self._edit_note_text(
                        user_name, model_type, key_str, kd, current_text,
                        group_name, table, expected_entry,
                    )
                )
            # note 历史记录
            menu.addSeparator()
            lock_action()
            action_history = menu.addAction(tr("查看历史记录"))
            if action_history:
                action_history.triggered.connect(
                    lambda: self._show_history_dialog(user_name, model_type, key_str, kd.label)
                )
            viewport = table.viewport()
            if viewport:
                menu.exec(viewport.mapToGlobal(pos))
            return

        # 获取该字段的自定义 steps（Quota、Regen 和 Stock 模型支持）
        kd_steps: list[StepDef] = []
        kd_increment_only = False
        if model_type == MODEL_QUOTA and isinstance(kd, QuotaKeyDef):
            kd_steps = kd.steps
            kd_increment_only = kd.increment_only
        elif model_type == MODEL_REGEN and isinstance(kd, RegenKeyDef):
            kd_steps = kd.steps
        elif model_type == MODEL_STOCK and isinstance(kd, StockKeyDef):
            kd_steps = kd.steps

        # 快捷用途在上、快捷来源在下；每个非空分组之间才添加分隔线。
        # increment_only 模式不展示用途，零幅度不构成快捷操作。
        quick_groups = [
            [] if kd_increment_only else [step for step in kd_steps if step.value < 0],
            [step for step in kd_steps if step.value > 0],
        ]
        has_quick_actions = False
        for steps in quick_groups:
            if not steps:
                continue
            if has_quick_actions:
                menu.addSeparator()
            for step in steps:
                val_label = f"+{step.value}" if step.value > 0 else str(step.value)
                label = f"{step.source}({val_label})" if step.source else val_label
                action = menu.addAction(label)
                if action:
                    action.triggered.connect(
                        lambda checked, s=step: self._adjust_value(
                            user_name, model_type, key_str, kd, current_value, s.value,
                            trigger_sync=True, source=s.source, expected_entry=expected_entry,
                        )
                    )
            has_quick_actions = True

        if has_quick_actions:
            menu.addSeparator()

        action_inc = menu.addAction(tr("增加..."))
        if action_inc:
            action_inc.triggered.connect(
                lambda: self._adjust_value_custom(
                    user_name, model_type, key_str, kd, current_value, direction=1,
                    expected_entry=expected_entry,
                )
            )
        # 单向增加模式下不提供减少
        if not kd_increment_only:
            action_dec = menu.addAction(tr("减少..."))
            if action_dec:
                action_dec.triggered.connect(
                    lambda: self._adjust_value_custom(
                        user_name, model_type, key_str, kd, current_value, direction=-1,
                        expected_entry=expected_entry,
                    )
                )

        # 覆写：直接设定值，不走 sync
        action_override = menu.addAction(tr("覆写..."))
        if action_override:
            action_override.triggered.connect(
                lambda: self._override_value_custom(
                    user_name, model_type, key_str, kd, current_value
                )
            )

        # 历史记录
        menu.addSeparator()
        lock_action()
        action_history = menu.addAction(tr("查看历史记录"))
        if action_history:
            action_history.triggered.connect(
                lambda: self._show_history_dialog(user_name, model_type, key_str, kd.label)
            )

        viewport = table.viewport()
        if viewport:
            menu.exec(viewport.mapToGlobal(pos))

    def _toggle_profile_lock(  # type: ignore[misc]
        self: ProfileTab,
        user_name: str,
        model_type: str,
        key: str,
        label: str,
        is_locked: bool,
    ) -> None:
        """锁定 / 解锁该用户的这个 key（二次确认）。

        锁定后引擎完全忽略该值：读取返回空、写入被拒绝、周期重置不再发生，
        所以值永久停留在锁定时的样子；解锁后一切照旧，值保持原状。
        """
        from ...core.profile.events import notify_updated
        from ...core.profile.repository import db_set_locked, db_unlock

        if is_locked:
            title = tr("解锁")
            prompt = tr(
                "解除 {user} 的「{label}」锁定？\n"
                "解锁后自动任务会重新读取并更新该 key。"
            ).format(user=user_name, label=label)
        else:
            title = tr("锁定")
            prompt = tr(
                "锁定 {user} 的「{label}」？\n"
                "锁定后引擎忽略该值：自动任务不再读取或写入，周期重置也会停止，"
                "值永久停在当前状态。\n随时可以右键解锁。"
            ).format(user=user_name, label=label)
        if QMessageBox.question(
            self, title, prompt,
        ) != QMessageBox.StandardButton.Yes:
            return

        changed = (
            db_unlock(user_name, model_type, key) if is_locked
            else db_set_locked(user_name, model_type, key)
        )
        if changed:
            logger.info(
                f"profile {user_name}.{model_type}.{key} "
                f"{'已解锁' if is_locked else '已锁定'}")
            notify_updated(user_name)
        self.refresh()

    # ─── 数据写入与增量 ──────────────────────────────────────

    def _adjust_value(  # type: ignore[misc]
        self: ProfileTab,
        user_name: str,
        model_type: str,
        key: str,
        kd,
        current_value,
        delta: int | float,
        trigger_sync: bool = True,
        source: str = "",
        expected_entry: Entry | _ExpectAbsent | None = None,
        use_cas: bool = True,
        regen_progress_source: str = "current",
        force_write: bool = False,
        set_value: float | None = None,
        missing_entry: bool = False,
    ):
        """按增量数值写回。

        UI 只负责收集上下文、处理提示和刷新；写入语义统一委托 profile.service.profile_action。

        missing_entry: 空白单元格本来没有记录。用户显式输入 0 时 delta 为 0，
        但这次写入的语义是「留下明确为零的记录」，不能按同值无操作丢弃。
        """
        if delta == 0 and not missing_entry:
            return
        from ...core.profile.service import (
    ProfileWriteConflict,
            profile_action,
        )
        def complete(error):
            if isinstance(error, ProfileWriteConflict):
                log_failure(f"{user_name} {model_type}.{key} CAS 冲突，本次增量操作未写入", error)
                QMessageBox.warning(self, tr("写入冲突"),
                                    tr("该数值已被其他进程更新，本次增量操作未写入。请刷新后重试。"))
            elif error:
                log_failure(f"{user_name} {model_type}.{key} 回写失败", error)
                QMessageBox.warning(self, tr("保存失败"), tr("回写用户数据失败:\n{e}").format(e=error))
            elif kd is not None and source:
                self._register_new_source(
                    kd, source, "sources" if delta > 0 else "uses")
            current_group = self._get_current_group_name()
            table = self._tables.get(current_group)
            if table:
                self._refresh_group(current_group, table)

        _write_profile(self, lambda: profile_action(
            user_name, key,
            model_type=model_type,
            delta=delta if set_value is None else None,
            set_value=set_value,
            source=source,
            # 操作可能排队；增量按执行时当前值计算，覆写保留用户指定的目标值语义。
            current_value=None if trigger_sync else current_value,
            expected_entry=expected_entry,
            trigger_sync=trigger_sync,
            use_cas=use_cas,
            regen_progress_source=regen_progress_source,
            # 建记录时新值仍是 0，必须让 service 也跳过同值短路。
            force_write=force_write or missing_entry,
        ), complete)

    def _register_new_source(self: ProfileTab, kd: KeyDef, source: str, field_name: str) -> None:  # type: ignore[misc]
        """新词条追加到锁内重读后的来源/用途词表，避免改到过期单例。"""
        from ...core.profile.schema import edit_profile_config

        if not source or field_name not in ("sources", "uses"):
            return
        try:
            with edit_profile_config() as edit:
                current = edit.schema.get_key(kd.key)
                vocab = list(getattr(current, field_name, []) or []) if current is not None else []
                if current is None or source in vocab:
                    edit.skip()
                    return
                getattr(current, field_name).append(source)
        except Exception as e:
            logger.warning(f"持久化新词条 '{source}' 失败: {e}")

    def _adjust_value_custom(  # type: ignore[misc]
        self: ProfileTab,
        user_name: str,
        model_type: str,
        key: str,
        kd,
        current_value,
        direction: int = 0,
        expected_entry: Entry | _ExpectAbsent | None = None,
    ):
        """自定义增量数值（带来源/用途选择）

        direction: 1=增加（展示来源词表），-1=减少（展示用途词表），
            0=双向（两类叠加，来源在上）。
        """
        # 根据 direction 选择词表与标签
        if direction > 0:
            min_val = 0
            prompt = tr_label('增加量')
            vocab = kd.sources
            vocab_label = tr("来源")
        elif direction < 0:
            min_val = 0
            prompt = tr_label('减少量')
            vocab = kd.uses
            vocab_label = tr("用途")
        else:
            min_val = -999999
            prompt = tr_label('增量（正增负减）')
            vocab = kd.sources + [u for u in kd.uses if u not in kd.sources]
            vocab_label = tr("来源")

        if kd.decimal:
            current_text = format_number_text(current_value)
            is_float = True
        else:
            current_text = str(int(current_value))
            is_float = False

        value, source, _sync, ok = ask_value_dialog(
            self,
            title=tr("自定义增量 - {label}").format(label=kd.label),
            hint=tr("当前值: {val}").format(val=current_text),
            prompt=prompt,
            is_float=is_float,
            min_val=min_val,
            sources=vocab,
            source_label=vocab_label,
        )
        if not ok:
            return

        delta = float(value) if is_float else int(value)

        # 根据 direction 调整 delta 符号
        if direction > 0:
            delta = abs(delta)
        elif direction < 0:
            delta = -abs(delta)

        # 检查减少后是否小于 0
        new_value = current_value + delta
        if new_value < 0:
            QMessageBox.warning(
                None, tr("数值无效"),
                tr("减少后数值不能小于 0（当前值: {cur}，输入: {inp}）").format(cur=int(current_value), inp=int(abs(delta)))
            )
            return

        # 自定义增量属于 action，触发 sync_targets 同步
        self._adjust_value(
            user_name, model_type, key, kd, current_value, delta,
            trigger_sync=True, source=source, expected_entry=expected_entry,
        )

    def _override_value_custom(  # type: ignore[misc]
        self: ProfileTab,
        user_name: str,
        model_type: str,
        key: str,
        kd,
        current_value,
    ):
        """覆写（编辑语义）：输入目标值，计算 delta 走 CAS 写入。

        默认不勾选「同步变更依赖方」→ 纯覆写语义（仅写本 key，不触发任何同步）；
        需要连带更新依赖方时再手动勾选，才走 action 路径触发 sync_targets。
        """
        if kd.decimal:
            current_text = format_number_text(current_value)
            is_float = True
        else:
            current_text = str(int(current_value))
            is_float = False

        value, source, sync_checked, ok = ask_value_dialog(
            self,
            title=tr("覆写 - {label}").format(label=kd.label),
            hint=tr("当前值: {val}").format(val=current_text),
            prompt=tr_label('新值'),
            is_float=is_float,
            min_val=0,
            sources=kd.sources + [u for u in kd.uses if u not in kd.sources],
            initial_value=current_value,
            sync_checkbox=True,
            sync_default=False,
            source_label=tr("来源/用途"),
        )
        if not ok:
            return

        new_value = value
        delta = new_value - current_value
        force_target_write = (
            model_type == MODEL_REGEN
            and _is_continuous_regen(kd)
            and abs(new_value - math.floor(new_value)) > 1e-9
        )
        if kd.decimal:
            # 初值按显示精度回填，用户「打开就确定」时不该把值截断成显示精度
            if format_number_text(new_value) == format_number_text(current_value):
                return
        elif delta == 0:
            return

        # sync_checked=True: 触发 sync_targets 同步
        # sync_checked=False: 纯覆写语义（不触发同步；账本 op_type 仍记 set）
        self._adjust_value(
            user_name, model_type, key, kd, current_value, delta,
            trigger_sync=sync_checked, source=source, use_cas=False,
            regen_progress_source="target",
            force_write=force_target_write,
            set_value=new_value,
        )

    def _edit_note_text(  # type: ignore[misc]
        self: ProfileTab,
        user_name: str,
        model_type: str,
        key: str,
        kd,
        current_text: str,
        group_name: str = "",
        table: QTableWidget | None = None,
        expected_entry: Entry | _ExpectAbsent | None = None,
    ) -> None:
        """弹出多行文本输入框编辑 note 文本"""
        from ...core.profile.service import profile_action

        text, ok = QInputDialog.getMultiLineText(
            self,
            tr("编辑备注 - {label}").format(label=kd.label),
            tr_label('备注内容'),
            current_text,
        )
        if not ok:
            return

        def complete(error):
            if error:
                log_failure(f"{user_name} {key} 备注写入失败", error)
                QMessageBox.warning(self, tr("保存失败"), tr("回写用户数据失败:\n{e}").format(e=error))
            current_group = group_name or self._get_current_group_name()
            current_table = self._tables.get(current_group)
            if current_table:
                self._refresh_group(current_group, current_table)
        _write_profile(self, lambda: profile_action(
            user_name, key,
            model_type=model_type,
            set_value=text,
            source="",
            # 对话框开着的时候别人改过这段备注 → 报冲突，不覆盖。
            expected_entry=expected_entry, use_cas=True,
        ), complete)

    def _show_history_dialog(  # type: ignore[misc]
        self: ProfileTab,
        user_name: str | None, model_type: str, key: str, key_label: str,
    ) -> None:
        """打开共用的变更记录对话框；入口只决定初始范围，条件可以再放宽。"""
        scope = HistoryScope(
            model_type=model_type, key=key, key_label=key_label,
            username=user_name,
        )
        dialog = HistoryDialog(scope, self)
        dialog.exec()
        if dialog.values_changed:
            self.refresh()


# ─── 值解析（模块级） ────────────────────────────────────────────


def _parse_value(raw: str, model_type: str, kd: KeyDef):
    """解析用户输入值，返回解析后的值或 _PARSE_ERROR"""
    # decimal 类型的 key 统一走 float 解析
    if kd.decimal:
        try:
            return float(raw) if raw else 0.0
        except ValueError:
            QMessageBox.warning(None, tr("输入错误"), f"{kd.label} 必须是数字")
            return _PARSE_ERROR

    if model_type == MODEL_QUOTA:
        # quota 可以是 int 或 bool（如 shop_of_week）
        if isinstance(kd, QuotaKeyDef) and kd.cap is not None:
            try:
                return int(raw) if raw else 0
            except ValueError:
                QMessageBox.warning(None, tr("输入错误"), tr("{label} 必须是整数").format(label=kd.label))
                return _PARSE_ERROR
        # 无 cap 的 quota 可能是 bool
        upper = raw.upper()
        if upper in ("Y", "TRUE", "1", tr("是"), "YES"):
            return True
        if upper in ("", "N", "FALSE", "0", tr("否"), "NO"):
            return False
        try:
            return int(raw)
        except ValueError:
            return raw

    if model_type == MODEL_REGEN:
        try:
            return int(raw) if raw else 0
        except ValueError:
            QMessageBox.warning(None, tr("输入错误"), tr("{label} 必须是整数").format(label=kd.label))
            return _PARSE_ERROR

    if model_type == MODEL_STOCK:
        try:
            return int(raw) if raw else 0
        except ValueError:
            QMessageBox.warning(None, tr("输入错误"), tr("{label} 必须是整数").format(label=kd.label))
            return _PARSE_ERROR

    return raw
