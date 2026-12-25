"""游戏配置对话框

独立窗口，管理装备配置、词条配置与流派配置。
"""

from datetime import datetime

from PyQt6.QtCore import Qt, QTimer
from PyQt6.QtWidgets import (
    QDialog,
    QDialogButtonBox,
    QHBoxLayout,
    QLabel,
    QMessageBox,
    QVBoxLayout,
)

from .....core.config.resolver import get_resolver
from .....i18n import tr, tr_label
from .....ui.config_origin import layer_style, origin_tooltip
from .....ui.widgets.button_styles import apply_dialog_button_box_style
from .....ui.widgets.layout_helpers import set_status_tone
from ...core.config import get_game_config
from ...core.config.game_config_files import GAME_CONFIG_FILES
from .config_tab import GameConfigTab


class GameConfigDialog(QDialog):
    """游戏配置对话框"""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle(tr("游戏配置"))
        self.setMinimumSize(900, 700)
        self.resize(1200, 900)
        self.setWindowFlags(
            self.windowFlags()
            | Qt.WindowType.WindowMinimizeButtonHint
            | Qt.WindowType.WindowMaximizeButtonHint
        )

        self._layout = QVBoxLayout(self)
        self._layout.setContentsMargins(8, 8, 8, 8)

        # manager 是进程级单例；每次打开都重读一次，以便发现
        # 两次对话框之间的外部改动。YAML 未变时只做 stat + 缓存拷贝。
        manager = get_game_config()
        manager.reload()
        # 打开时读到的就是用户眼里的「当前内容」，编辑基线必须同步到同一份。
        # 否则保存时仍比对启动那一刻的旧字节，把打开前（在线下发、另一实例、
        # 外部编辑器）发生过的改动报成「编辑期间磁盘被改」。
        self._renew_baselines()
        self._data = manager.get_raw()
        self._dirty = False
        self._tab = GameConfigTab(
            self, data=self._data, on_changed=self._mark_dirty)
        self._layout.addWidget(self._tab)

        self._buttons = QDialogButtonBox(
            QDialogButtonBox.StandardButton.Save
            | QDialogButtonBox.StandardButton.Discard)
        self._save_button = self._buttons.button(
            QDialogButtonBox.StandardButton.Save)
        self._save_button.setText(tr("保存"))
        self._save_button.setEnabled(False)
        self._discard_button = self._buttons.button(
            QDialogButtonBox.StandardButton.Discard)
        self._discard_button.setText(tr("撤销"))
        self._discard_button.setEnabled(False)
        self._buttons.accepted.connect(self._save)
        self._discard_button.clicked.connect(self._discard_changes)
        apply_dialog_button_box_style(self._buttons)

        bottom = QHBoxLayout()
        self._version_title = QLabel(tr_label('游戏配置版本'))
        self._version_value = QLabel()
        self._version_value.setObjectName("game_config_version")
        self._save_status = QLabel()
        bottom.addWidget(self._version_title)
        bottom.addWidget(self._version_value)
        bottom.addStretch(1)
        bottom.addWidget(self._save_status)
        bottom.addWidget(self._buttons)
        self._layout.addLayout(bottom)
        self._refresh_version_info()

    def _refresh_version_info(self) -> None:
        resolver = get_resolver()
        entries = []
        for rel_path in GAME_CONFIG_FILES:
            current = resolver.describe_entity(rel_path)
            entries.append((rel_path, current))
        versions = {item.version for _, item in entries}
        layers = {item.layer for _, item in entries}
        version = next(iter(versions)) if len(versions) == 1 else None
        self._version_value.setText(
            "混合" if len(versions) > 1 else
            ("-" if version is None else f"v{version}"))
        self._version_value.setStyleSheet(
            layer_style(next(iter(layers))) if len(layers) == 1 else "")
        tips = []
        for rel_path, current in entries:
            name = rel_path.rsplit("/", 1)[-1]
            available = resolver.list_entity_origins(rel_path)
            tips.append(f"{name}\n{origin_tooltip(current, available)}")
        tip = "\n\n".join(tips)
        self._version_title.setToolTip(tip)
        self._version_value.setToolTip(tip)

    def _renew_baselines(self) -> None:
        """把游戏配置这 7 份文件的编辑基线对齐到当前磁盘。

        只刷新本对话框负责的文件；同时打开的场景/布局编辑器仍用各自的
        旧基线做并发检查，不会被这里清空。
        """
        get_resolver().renew_edit_baselines(tuple(GAME_CONFIG_FILES))

    def _mark_dirty(self) -> None:
        self._dirty = True
        self._save_status.clear()
        self._save_button.setEnabled(True)
        self._discard_button.setEnabled(True)

    def _save(self) -> None:
        error = self._tab.validate()
        if error:
            QMessageBox.warning(self, tr("保存失败"), error)
            return
        try:
            get_game_config().save(self._data)
            self._tab.save_auxiliary_config()
        except Exception as exc:  # noqa: BLE001 - 保存失败必须留在对话框中
            QMessageBox.warning(self, tr("保存失败"), str(exc))
            return
        self._dirty = False
        self._save_button.setEnabled(False)
        self._discard_button.setEnabled(False)
        self._tab.on_saved()
        self._refresh_version_info()
        set_status_tone(
            self._save_status,
            tr("已保存（{time}）").format(
                time=datetime.now().strftime("%H:%M:%S")),
            tone="success",
        )

    def _discard_changes(self) -> None:
        if not self._dirty:
            return
        answer = QMessageBox.question(
            self,
            tr("撤销游戏配置"),
            tr("确定撤销本次所有未保存的游戏配置更改吗？"),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if answer != QMessageBox.StandardButton.Yes:
            return
        manager = get_game_config()
        manager.reload()
        # 撤销后界面内容换成了磁盘上的最新内容，基线同样要跟上。
        self._renew_baselines()
        self._data = manager.get_raw()
        old_tab = self._tab
        self._tab = GameConfigTab(
            self, data=self._data, on_changed=self._mark_dirty)
        self._layout.replaceWidget(old_tab, self._tab)
        old_tab.deleteLater()
        self._dirty = False
        self._save_status.clear()
        self._save_button.setEnabled(False)
        self._discard_button.setEnabled(False)
        self._refresh_version_info()

    def _confirm_discard(self) -> bool:
        if not self._dirty:
            return True
        answer = QMessageBox.question(
            self,
            tr("未保存的更改"),
            tr("游戏配置有未保存的更改，确定退出并放弃这些更改吗？"),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        return answer == QMessageBox.StandardButton.Yes

    def reject(self) -> None:
        if self._confirm_discard():
            super().reject()

    def closeEvent(self, event) -> None:
        if self._confirm_discard():
            # 先清脏再走 QDialog 默认关闭链，确保 rejected/finished 正常发出，
            # 同时避免默认 closeEvent -> reject 时重复询问。
            self._dirty = False
            super().closeEvent(event)
        else:
            event.ignore()

    def select_school_base_attr(
        self, school: str | None, base_attr: str | None,
    ) -> None:
        """显示后打开流派配置，有指定属性时再定位。"""
        QTimer.singleShot(
            0, lambda: self._tab.select_school_base_attr(school, base_attr),
        )
