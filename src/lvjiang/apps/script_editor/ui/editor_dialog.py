"""脚本编辑对话框 - 新建 / 编辑 / 删除 .wf 工作流脚本

从「工具 → 脚本编辑」打开（F6）。左侧是 workflows 整棵目录树的合并视图
（见 ``workflows.file_tree``：system ∪ local，local 影子优先，不做任何过滤），
中间是代码 / 元数据 / 录制工作区，右侧是指令与调试面板
（「指令」Tab：快捷指令式选操作填槽位插入，见 ``action_palette``；「调试」Tab：截图画布
取点/取色/取区域 → 插入脚本；运行/单步/继续/暂停/停止 + 当前行高亮 + 变量表 + 日志，
见 ``workbench.DebugPanel``）。

写入走 ConfigResolver：开发模式写 system，用户模式写 local 影子
（与脚本配置 / 场景管理同一套模式判定），所以用户改系统脚本不会污染
system 目录。

用户模式下**系统脚本只读**：编辑区置灰，要改必须先右键「复制到本地」。
这一步不是多余的仪式——复制之后该文件就成了 local 影子，从此收不到任何
系统更新（实体文件是整文件影子，不做内容合并），代价得让用户明确知道。
开发模式直接写 system，不受此限。

校验分两档：
- 「检查」只做语法解析，不需要保存；
- 「保存」落盘后再跑一遍引擎的 validate_only（语法 + import 链 + 命名等待 +
  布局引用），判据与真正执行共用，预检放过的上机不会炸。

复制之后想反悔，右键「还原为系统」丢掉本地那份——没有这条回头路，
「复制到本地」就是单行道：改坏了既删不掉（系统内容受保护）也回不去。

新建脚本由模板带上 ``runnable`` / ``batchable``，因此建好即可在日常页看到
（未声明这两个字段的 .wf 不会被发现层注册）。
**新建**的脚本 id 不允许 ``_`` 前缀（发现层把 ``_*.wf`` 当临时文件跳过，
建出来也跑不了）；但这只约束新建，树上照旧展示磁盘上的每一个 ``.wf``，
包括录制产物与 ``_editor_run.wf`` 这类临时文件——它们同样是用户要打开的东西。
新建 / 另存为落在**当前选中文件所在目录**，不会莫名跑回顶层。
"""
from __future__ import annotations

import re
import shutil
from dataclasses import dataclass
from pathlib import Path

from loguru import logger
from PyQt6.QtCore import QEvent, QRegularExpression, QSize, Qt
from PyQt6.QtGui import (
    QColor,
    QFont,
    QIcon,
    QPainter,
    QPixmap,
    QSyntaxHighlighter,
    QTextCharFormat,
    QTextCursor,
    QTextDocument,
)
from PyQt6.QtWidgets import (
    QDialog,
    QHBoxLayout,
    QLabel,
    QMenu,
    QMessageBox,
    QPushButton,
    QSizePolicy,
    QSplitter,
    QStyle,
    QTabWidget,
    QTreeWidget,
    QTreeWidgetItem,
    QVBoxLayout,
    QWidget,
)

from lvjiang.core.config.resolver import LAYER_LOCAL, LAYER_SYSTEM, get_resolver
from lvjiang.i18n import tr, tr_label
from lvjiang.ui.widgets.button_styles import apply_button_style
from lvjiang.ui.widgets.dialog_guards import EscapeCloseConfirmationMixin
from lvjiang.ui.widgets.layout_helpers import set_status_tone
from lvjiang.ui.widgets.theme import current_tokens, get_theme_manager
from lvjiang.workflows.file_tree import (
    WORKFLOWS_DIR,
    WorkflowFile,
    list_directories,
    list_workflow_files,
)
from lvjiang.workflows.metadata import SCRIPT_ID_RE, metadata_error

from .wf_code_edit import WfCodeEdit

# ─── 纯逻辑（可离线测试）────────────────────────────────

@dataclass(frozen=True)
class ScriptEntry:
    """树上一个节点：合并视图里的元信息 + 实际解析到的磁盘路径"""

    file: WorkflowFile
    path: Path

    @property
    def rel_path(self) -> str:
        """相对 workflows 根的 posix 路径，如 ``subcall/nav.wf``——节点唯一键"""
        return self.file.rel_path

    @property
    def id(self) -> str:
        """文件名去掉 .wf。**同名不同目录会重复**，别拿它当键"""
        return self.file.name[:-3] if self.file.name.endswith(".wf") else self.file.name

    @property
    def name(self) -> str:
        return self.file.name

    @property
    def parent(self) -> str:
        return self.file.parent

    @property
    def layer(self) -> str:
        return self.file.layer


def validate_script_id(sid: str) -> str | None:
    """合法返回 None，否则返回错误说明"""
    sid = (sid or "").strip()
    if not sid:
        return tr("脚本 id 不能为空")
    if sid.startswith("_"):
        return tr("脚本 id 不能以 _ 开头（发现层会把它当临时文件跳过）")
    if SCRIPT_ID_RE.fullmatch(sid) is None:
        return tr("脚本 id 只能用 Unicode 字母、数字、下划线，且以字母开头")
    return None


def script_rel_path(sid: str) -> str:
    """顶层脚本 id → resolver 相对路径（新建时用）"""
    return f"{WORKFLOWS_DIR}/{sid}.wf"


def wf_rel_path(rel_path: str) -> str:
    """workflows 内相对路径（含 .wf）→ resolver 相对路径"""
    return f"{WORKFLOWS_DIR}/{rel_path}"


def join_rel(parent: str, sid: str) -> str:
    """目录 + id → workflows 内相对路径；顶层 parent 传空串"""
    return f"{parent}/{sid}.wf" if parent else f"{sid}.wf"


_TRACE_REF = re.compile(r'^\s*replay\s+input_trace\s+"([^"]+)"', re.MULTILINE)


def copy_trace_dependencies(text: str, source: Path, target: Path,
                            source_root: Path, target_root: Path) -> None:
    """迁移脚本时复制它引用的相对轨迹，保留原脚本可用直到迁移完成。"""
    for reference in set(_TRACE_REF.findall(text)):
        old = (source.parent / reference).resolve()
        new = (target.parent / reference).resolve()
        if not old.is_relative_to(source_root.resolve()) or not new.is_relative_to(target_root.resolve()):
            raise ValueError(tr("录制轨迹引用超出工作流目录：{ref}").format(ref=reference))
        if not old.is_file():
            raise FileNotFoundError(tr("找不到录制轨迹：{path}").format(path=old))
        if new.is_file():
            if old.read_bytes() != new.read_bytes():
                raise FileExistsError(tr("目标位置已有不同的录制轨迹：{path}").format(path=new))
            continue
        new.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(old, new)


def list_script_files() -> list[ScriptEntry]:
    """workflows 整棵树的合并视图（local 影子优先），按路径排序

    过滤规则在 ``file_tree`` 里统一定义（结论是：不过滤）。这里只补上
    resolver 解析出的真实磁盘路径，供编辑区读写。
    """
    resolver = get_resolver()
    out: list[ScriptEntry] = []
    for f in list_workflow_files():
        p = resolver.resolve_read(wf_rel_path(f.rel_path))
        if p is None:
            continue
        out.append(ScriptEntry(file=f, path=Path(p)))
    return out


def new_script_text(name: str, env: tuple[str, ...] = ("android", "desktop")) -> str:
    """新建脚本模板：front-matter + 带注释的骨架

    必须带 ``runnable`` / ``batchable``：发现层对未声明的 .wf 一律不注册，
    新建的脚本会立刻出现在日常列表里，全靠模板里这两行。
    """
    env_list = ", ".join(env)
    return (
        f"#% name: {name}\n"
        f"#% runnable: true\n"
        f"#% batchable: true\n"
        f"#% env: [{env_list}]\n"
        "\n"
        "# 在这里写工作流。常用指令：\n"
        "#   click [scene].[region] after wait @page_refresh\n"
        "#   scan [scene].[region] as $text by contains \"关键字\"\n"
        "#   find as $hit by image \"模板名\"\n"
        "#   if $hit\n"
        "#       click $hit\n"
        "#   end\n"
        "# 语法文档：docs/40-reference/02-dsl/README.md\n"
        "\n"
        "log \"开始\"\n"
    )


def check_syntax(text: str) -> list[str]:
    """只做语法解析；返回问题清单（空 = 通过）

    lark 的词法/语法错误带行列；transformer 里抛的 WorkflowUserError 会被包成
    VisitError，解出原始异常的消息。
    """
    from lark.exceptions import UnexpectedInput, VisitError

    from lvjiang.workflows.engine.signals import WorkflowUserError
    from lvjiang.workflows.grammar import parse_text

    try:
        parse_text(text)
    except UnexpectedInput as e:
        line = getattr(e, "line", "?")
        col = getattr(e, "column", "?")
        snippet = ""
        try:
            snippet = e.get_context(text, span=40).strip()
        except Exception:  # noqa: BLE001 — get_context 对某些错误类型不可用
            pass
        msg = tr("第 {line} 行第 {col} 列：语法错误").format(line=line, col=col)
        return [f"{msg}\n{snippet}" if snippet else msg]
    except VisitError as e:
        orig = getattr(e, "orig_exc", None)
        return [str(orig) if isinstance(orig, WorkflowUserError) else str(e)]
    except WorkflowUserError as e:
        return [str(e)]
    except Exception as e:  # noqa: BLE001 — 把解析器内部错误也当问题展示，不让对话框崩
        return [f"{type(e).__name__}: {e}"]
    return []


def validate_with_layout(path: Path, layout, delay_params: dict | None) -> list[str]:
    """落盘后的完整静态校验（语法 + import 链 + 命名等待 + 布局引用）

    与真执行共用 WorkflowEngine._load_and_validate；硬件后端传 None，
    validate_only 不碰它们。
    """
    from lvjiang.workflows.engine import WorkflowEngine
    from lvjiang.workflows.engine.signals import WorkflowUserError

    engine = WorkflowEngine(
        capture=None, ocr=None, input_ctrl=None,  # type: ignore[arg-type]
        layout=layout, delay_params=delay_params or {},
    )
    try:
        engine.validate_only(path)
    except WorkflowUserError as e:
        return [str(e)]
    except Exception as e:  # noqa: BLE001
        return [f"{type(e).__name__}: {e}"]
    return []


# ─── 语法高亮 ───────────────────────────────────────────

def _fmt(color: str, bold: bool = False, italic: bool = False) -> QTextCharFormat:
    f = QTextCharFormat()
    f.setForeground(QColor(color))
    if bold:
        f.setFontWeight(QFont.Weight.Bold)
    if italic:
        f.setFontItalic(True)
    return f


class WfHighlighter(QSyntaxHighlighter):
    """.wf 语法高亮；关键字集合与 VS Code 扩展的 tmLanguage 同源，另补 press/move/scroll/image"""

    _CONTROL = r"\b(if|else|end|for|in|loop|while|until|break|continue|return|goto|try|catch|timeline)\b"
    _COMMANDS = (
        r"\b(app|click|place|move|scroll|drag|press|paste|replay|wait|scan|recognize|collect|log|screenshot|"
        r"scene|eval|default|global|align|find|import|def|call)\b"
    )
    _MODIFIERS = r"\b(view|unknown|as|by|where|on|group|hold|rich|full|with|using|stable|threshold|interval|duration|least|from|last|screen|exact|scale|to)\b"
    _TIMING = r"\b(before|after|around)\b"
    _MATCH = r"\b(equals_any|contains_any|equals|contains|image)\b"
    _CONST = r"\b(true|false|null|not|and|or|is_empty|up|down|left|right|session|context)\b"

    def __init__(self, doc: QTextDocument):
        super().__init__(doc)
        rules = [
            (self._CONTROL, _fmt("#af00db", bold=True)),
            (self._COMMANDS, _fmt("#0000ff", bold=True)),
            (self._MODIFIERS, _fmt("#0070c1")),
            (self._TIMING, _fmt("#0070c1")),
            (self._MATCH, _fmt("#267f99")),
            (self._CONST, _fmt("#0000ff")),
            (r"\b[0-9]+(\.[0-9]+)?\b", _fmt("#098658")),
            (r"\$[A-Za-z_][A-Za-z0-9_]*", _fmt("#001080")),
            (r"@[A-Za-z_][A-Za-z0-9_]*", _fmt("#795e26")),
            (r"\[[^\]\n]+\]", _fmt("#267f99")),
            (r"\"(?:[^\"\\\n]|\\.)*\"", _fmt("#a31515")),
            (r"#%.*$", _fmt("#008000", italic=True)),
            (r"#(?!%).*$", _fmt("#6a9955", italic=True)),
        ]
        self._rules = [(QRegularExpression(p), f) for p, f in rules]

    def highlightBlock(self, text: str | None) -> None:  # noqa: N802 — Qt 虚函数
        if not text:
            return
        for regex, fmt in self._rules:
            it = regex.globalMatch(text)
            while it.hasNext():
                m = it.next()
                self.setFormat(m.capturedStart(), m.capturedLength(), fmt)


# ─── 对话框 ─────────────────────────────────────────────

class ScriptEditorDialog(EscapeCloseConfirmationMixin, QDialog):
    """脚本列表 + 编辑区 + 新建/保存/另存为/删除/检查"""

    def __init__(self, main_window=None):
        super().__init__(main_window)
        self._main = main_window
        self._entries: list[ScriptEntry] = []
        self._file_items: dict[str, QTreeWidgetItem] = {}
        self._dir_items: dict[str, QTreeWidgetItem] = {}
        self._current: ScriptEntry | None = None
        self._dirty = False
        self._metadata_checked_text: str | None = None
        self._metadata_source_text: str | None = None
        self._pending_trace = None
        self._recording_active = False
        self._locked = False        # 工作台运行脚本期间锁定编辑
        self._changed_any = False   # 本次会话有无落盘变更（关闭后主窗口据此刷新）
        self.setWindowTitle(tr("脚本编辑"))
        self.setMinimumSize(960, 640)
        self._setup_ui()
        self._reload_list()

    # ─── UI ────────────────────────────────────────────

    def _setup_ui(self):
        root = QVBoxLayout(self)

        self.editor_toolbar = QWidget()
        btn_row = QHBoxLayout(self.editor_toolbar)
        btn_row.setContentsMargins(0, 0, 0, 0)
        self.btn_new = QPushButton(tr("新建"))
        self.btn_new.clicked.connect(self._on_new)
        self.btn_save = QPushButton(tr("保存"))
        self.btn_save.clicked.connect(self._on_save)
        self.btn_save_as = QPushButton(tr("另存为"))
        self.btn_save_as.clicked.connect(self._on_save_as)
        self.btn_delete = QPushButton(tr("删除"))
        self.btn_delete.clicked.connect(self._on_delete)
        self.btn_check = QPushButton(tr("检查"))
        self.btn_check.clicked.connect(self._on_check)
        apply_button_style(
            self.btn_new,
            self.btn_save,
            self.btn_save_as,
            self.btn_check,
        )
        apply_button_style(self.btn_delete, variant="danger")
        for b in (self.btn_new, self.btn_save, self.btn_save_as, self.btn_delete, self.btn_check):
            btn_row.addWidget(b)
        self.lbl_layer = QLabel("")
        # 文件信息紧跟最后一个动作按钮，左边界不随路径长度变化。
        # Ignored 让标签只使用按钮之后的剩余空间；长路径在自己的区域内裁切，
        # 不会反向挤动左侧按钮。
        self.lbl_layer.setSizePolicy(
            QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Fixed)
        self.lbl_layer.setMinimumWidth(0)
        self.lbl_layer.setAlignment(
            Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
        self.lbl_layer.setStyleSheet("color: palette(mid);")
        btn_row.addWidget(self.lbl_layer, 1)

        self.workspace_tabs = QTabWidget()
        edit_page = QWidget()
        edit_layout = QVBoxLayout(edit_page)
        edit_layout.setContentsMargins(8, 8, 8, 8)
        # 编辑动作属于“脚本编辑”页，而不是整个工作台。工具栏放在页内，
        # 主 Tab 始终位于它上方，切到配置页时不会产生按钮作用域不明的问题。
        edit_layout.addWidget(self.editor_toolbar)
        splitter = QSplitter(Qt.Orientation.Horizontal)
        self.tree = QTreeWidget()
        self.tree.setHeaderHidden(True)
        self.tree.setMinimumWidth(220)
        # 节点只写文件名。「来自哪一层」「能否独立启动」是另一层面的事，
        # 走选中态的 lbl_layer 与 tooltip，不往树上堆标记。
        self.tree.setUniformRowHeights(True)
        self.tree.setIndentation(16)
        self.tree.setIconSize(QSize(16, 16))
        self.tree.setAnimated(True)
        # 只调间距，不写颜色：颜色归全局主题样式表管（见 ui.widgets.theme），
        # 在这里硬编码 token 会在切换深浅色时留一块不跟着变的死角。
        self.tree.setStyleSheet(
            "QTreeWidget::item { padding: 5px 4px; }")
        self._icon_dir, self._icon_file = self._tree_icons()
        self._icon_id_conflict = self._id_conflict_icon()
        self.tree.currentItemChanged.connect(self._on_select)
        self.tree.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        self.tree.customContextMenuRequested.connect(self._on_tree_menu)
        splitter.addWidget(self.tree)

        right = QWidget()
        rl = QVBoxLayout(right)
        rl.setContentsMargins(0, 0, 0, 0)
        self.editor = WfCodeEdit()
        font = QFont("Menlo" if self._is_mac() else "Consolas")
        font.setStyleHint(QFont.StyleHint.Monospace)
        font.setPointSize(12)
        self.editor.setFont(font)
        self.editor.setTabStopDistance(4 * self.editor.fontMetrics().horizontalAdvance(" "))
        self.editor.setPlaceholderText(tr("左侧选择脚本，或点「新建」"))
        self.editor.setLineWrapMode(WfCodeEdit.LineWrapMode.NoWrap)
        self.editor.textChanged.connect(self._on_text_changed)
        self.editor.definition_requested.connect(self._open_proc_definition)
        self.editor.installEventFilter(self)
        self._highlighter = WfHighlighter(self.editor.document())
        self.lbl_metadata = QLabel("")
        self.lbl_metadata.setObjectName("workflow_metadata_error")
        self.lbl_metadata.setWordWrap(True)
        self.lbl_metadata.setTextInteractionFlags(
            Qt.TextInteractionFlag.TextSelectableByMouse)
        self.lbl_metadata.setProperty("status", "danger")
        self.lbl_metadata.setVisible(False)
        rl.addWidget(self.lbl_metadata)
        from .metadata_panel import MetadataPanel
        from .record_dialog import ScriptRecordDialog
        self.metadata_panel = MetadataPanel(self)
        self.metadata_panel.text_applied.connect(self._apply_metadata_text)
        self.metadata_panel.location_changed.connect(self._on_location_changed)
        self.record = ScriptRecordDialog(self._main, editor_host=self)
        self.code_tabs = QTabWidget()
        self.code_tabs.addTab(self.editor, tr("代码"))
        self.code_tabs.addTab(self.metadata_panel, tr("元数据"))
        self.code_tabs.addTab(self.record, tr("录制"))
        self.code_tabs.currentChanged.connect(self._on_code_tab_changed)
        rl.addWidget(self.code_tabs)
        self.lbl_status = QLabel("")
        self.lbl_status.setWordWrap(True)
        self.lbl_status.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self.lbl_status.setStyleSheet("padding: 4px;")
        set_status_tone(self.lbl_status, "", tone="muted")
        rl.addWidget(self.lbl_status)
        splitter.addWidget(right)

        from .action_palette import ActionPalette, default_providers
        from .workbench import DebugPanel
        self.debug = DebugPanel(self._main, self)
        self.palette = ActionPalette(default_providers(self._main, self.debug))
        self.palette.insert_requested.connect(self.insert_statement)
        tabs = QTabWidget()
        tabs.addTab(self.palette, tr("指令"))
        tabs.addTab(self.debug, tr("调试"))
        self.side_tabs = tabs
        splitter.addWidget(tabs)
        # 右侧辅助工具默认给 320px，但不把它写成最小宽度。
        # Ignored 让 splitter 不受调试画布等子控件的 sizeHint 限制；
        # 同时禁止折叠，因此可连续缩到极窄，但不会突然吸附为 0 消失。
        tabs.setSizePolicy(
            QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Expanding)
        splitter.setCollapsible(2, False)
        splitter.setStretchFactor(0, 0)
        splitter.setStretchFactor(1, 1)
        splitter.setStretchFactor(2, 0)
        splitter.setSizes([220, 640, 320])
        self.main_splitter = splitter
        edit_layout.addWidget(splitter, 1)
        self.workspace_tabs.addTab(edit_page, tr("脚本编辑"))
        # 记下编辑页引用：Tab 变多之后不能再靠"不是配置页就是编辑页"判断
        self._edit_tab_page = edit_page

        from .config_dialog import ScriptConfigDialog
        self.config_panel = ScriptConfigDialog(self._main, embedded=True)
        self.config_panel.preferences_saved.connect(self._preferences_saved)
        self.workspace_tabs.addTab(self.config_panel, tr("脚本配置"))

        from .builtin_panel import BuiltinFunctionPanel
        self.builtin_panel = BuiltinFunctionPanel()
        self.builtin_panel.locate_requested.connect(self._open_local_script)
        self.workspace_tabs.addTab(self.builtin_panel, tr("内置函数"))

        self.workspace_tabs.currentChanged.connect(self._on_workspace_tab_changed)
        root.addWidget(self.workspace_tabs, 1)

        self._refresh_buttons()

    def _tree_icons(self) -> tuple[QIcon, QIcon]:
        """目录 / 文件图标取系统标准图标，跟着平台与主题走"""
        style = self.style()
        if style is None:                      # 无 QStyle 的极端环境（离屏测试）
            return QIcon(), QIcon()
        return (style.standardIcon(QStyle.StandardPixmap.SP_DirIcon),
                style.standardIcon(QStyle.StandardPixmap.SP_FileIcon))

    @staticmethod
    def _id_conflict_icon() -> QIcon:
        """脚本 id 冲突专用的红色感叹号图标。"""
        pixmap = QPixmap(18, 18)
        pixmap.fill(Qt.GlobalColor.transparent)
        painter = QPainter(pixmap)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor(current_tokens().danger))
        painter.drawEllipse(1, 1, 16, 16)
        font = painter.font()
        font.setBold(True)
        font.setPixelSize(13)
        painter.setFont(font)
        painter.setPen(Qt.GlobalColor.white)
        painter.drawText(pixmap.rect(), Qt.AlignmentFlag.AlignCenter, "!")
        painter.end()
        return QIcon(pixmap)

    @staticmethod
    def _is_mac() -> bool:
        import sys
        return sys.platform == "darwin"

    # ─── 列表 ──────────────────────────────────────────

    def _reload_list(self, select_id: str | None = None):
        """重建目录树。``select_id`` 是 workflows 内相对路径（含 .wf）"""
        from lvjiang.workflows.discovery import (
            discover_scripts,
            invalidate_script_discovery_cache,
            last_discovery_problems,
        )

        self._entries = list_script_files()
        # 树不过滤，但要把元数据错误和 id 冲突标出来——否则用户在主界面
        # 找不到脚本，或不知道同 id 的哪一份正在生效。
        invalidate_script_discovery_cache()
        discover_scripts()
        problems = {item.wf_file: item for item in last_discovery_problems()}
        expanded = self._expanded_dirs()        # 重建会丢展开状态，先记下来
        was_blocked = self.tree.blockSignals(True)
        self.tree.clear()
        self._file_items = {}
        self._dir_items = {}
        dir_items = self._dir_items
        for d in list_directories([e.file for e in self._entries]):
            parent_dir, _, leaf = d.rpartition("/")
            node = QTreeWidgetItem([leaf])
            node.setIcon(0, self._icon_dir)
            node.setData(0, Qt.ItemDataRole.UserRole, None)   # 目录不可选中打开
            node.setFlags(node.flags() & ~Qt.ItemFlag.ItemIsSelectable)
            dir_items[d] = node
            (dir_items[parent_dir].addChild(node) if parent_dir
             else self.tree.addTopLevelItem(node))
        for e in self._entries:
            visible_name = e.name
            tooltip = f"{e.rel_path}\n{e.layer}: {e.path}"
            problem = problems.get(e.rel_path)
            if problem:
                if problem.code != "duplicate_id":
                    visible_name = f"⚠ {visible_name}"
                tooltip += "\n" + tr("脚本问题：{reason}").format(
                    reason=problem.message)
            item = QTreeWidgetItem([visible_name])
            item.setIcon(
                0,
                self._icon_id_conflict
                if problem and problem.code == "duplicate_id"
                else self._icon_file,
            )
            item.setData(0, Qt.ItemDataRole.UserRole, e.rel_path)
            item.setToolTip(0, tooltip)
            if problem:
                item.setForeground(
                    0, QColor(
                        get_theme_manager().tokens.danger
                        if problem.code == "duplicate_id"
                        else get_theme_manager().tokens.warning))
            (dir_items[e.parent].addChild(item) if e.parent
             else self.tree.addTopLevelItem(item))
            self._file_items[e.rel_path] = item
        for d, node in dir_items.items():
            # 必须等节点进了树才生效：脱离 model 的 QTreeWidgetItem 上
            # setExpanded 是空操作
            node.setExpanded(d in expanded)
        self.tree.blockSignals(was_blocked)
        target = select_id or (
            self._current.rel_path if self._current is not None else None)
        sel = self._file_items.get(target) if target else None
        if sel is None and self._current is None:
            sel = self._first_file_item()
        if sel is not None:
            self._reveal(sel)
            self.tree.setCurrentItem(sel)

    def _reload_list_silent(self, select_id: str) -> None:
        """保存等程序化刷新后由调用方加载文件，不触发切换草稿确认。"""
        blocked = self.tree.blockSignals(True)
        try:
            self._reload_list(select_id=select_id)
        finally:
            self.tree.blockSignals(blocked)

    def _expanded_dirs(self) -> set[str]:
        """当前展开着的目录（相对 workflows 根）"""
        return {d for d, node in getattr(self, "_dir_items", {}).items()
                if node.isExpanded()}

    @staticmethod
    def _reveal(item: QTreeWidgetItem) -> None:
        """展开到某个节点可见——选中子目录里的文件时必须做，否则光标落在
        收起的目录里，用户看不到自己在编辑哪一个"""
        node = item.parent()
        while node is not None:
            node.setExpanded(True)
            node = node.parent()

    def _first_file_item(self) -> QTreeWidgetItem | None:
        """根目录下的第一个文件。

        不往子目录里钻：子目录默认是收起的，钻进去等于开局就替用户展开一层
        目录，而且 subcall/ archived/ 这些本来就不是他要跑的东西。根目录一个
        文件都没有时才退而求其次，取树序第一个（照样得展开才看得见）。
        """
        roots = [self.tree.topLevelItem(i) for i in range(self.tree.topLevelItemCount())]
        for node in roots:
            if node.data(0, Qt.ItemDataRole.UserRole):
                return node
        stack = list(reversed(roots))
        while stack:
            node = stack.pop()
            if node.data(0, Qt.ItemDataRole.UserRole):
                return node
            stack.extend(node.child(i) for i in reversed(range(node.childCount())))
        return None

    def _entry(self, rel_path: str) -> ScriptEntry | None:
        return next((e for e in self._entries if e.rel_path == rel_path), None)

    def _open_proc_definition(self, definition) -> None:
        """打开 call 对应的 def。当前文件直接定位，其他文件走树切换确认。"""
        path = definition.path
        if path is None or (
            self._current is not None
            and self._current.path.resolve() == path.resolve()
        ):
            self._reveal_definition(definition.line)
            return
        entry = next(
            (item for item in self._entries if item.path.resolve() == path.resolve()),
            None,
        )
        target = self._file_items.get(entry.rel_path) if entry is not None else None
        if entry is None or target is None:
            self._set_status(
                tr("找不到过程 {name} 的定义").format(name=definition.name),
                error=True,
            )
            return
        self.tree.setCurrentItem(target)
        if self._current is not None and self._current.rel_path == entry.rel_path:
            self._reveal_definition(definition.line)

    def _reveal_definition(self, line: int) -> None:
        """切回代码页，并把光标放到 def 那一行。"""
        self.code_tabs.setCurrentWidget(self.editor)
        block = self.editor.document().findBlockByNumber(line - 1)
        if not block.isValid():
            return
        cursor = QTextCursor(block)
        self.editor.setTextCursor(cursor)
        self.editor.setFocus()
        self.editor.ensureCursorVisible()

    def _on_select(self, item: QTreeWidgetItem | None, _prev=None):
        if item is None:
            return
        rel = item.data(0, Qt.ItemDataRole.UserRole)
        if rel is None:                                     # 目录节点
            return
        if self._current is not None and rel == self._current.rel_path:
            return
        if not self._confirm_discard():
            self._restore_tree_selection()
            return
        if not self.record.confirm_script_change(rel):
            self._restore_tree_selection()
            return
        self._load_entry(self._entry(rel))

    def _restore_tree_selection(self) -> None:
        """拒绝切换时恢复当前脚本，避免文件树与编辑区指向不同文件。"""
        self.tree.blockSignals(True)
        try:
            self._reload_list(
                select_id=self._current.rel_path if self._current else None)
        finally:
            self.tree.blockSignals(False)

    # ─── 右键菜单 ──────────────────────────────────────

    def _on_tree_menu(self, pos):
        item = self.tree.itemAt(pos)
        rel = item.data(0, Qt.ItemDataRole.UserRole) if item is not None else None
        entry = self._entry(rel) if rel else None
        if entry is None:
            return
        menu = QMenu(self)
        if not self._is_editable(entry):
            menu.addAction(tr("复制到本地以修改")).triggered.connect(
                lambda: self._copy_to_local(entry))
        elif entry.file.overrides_system \
                and not get_resolver().is_dev_mode():
            # 覆盖了系统的影子：能还原，但不能删（删了这个实体就没了，
            # 而系统内容不允许用户删除）
            target = tr("系统")
            menu.addAction(tr("还原为{target}").format(target=target)).triggered.connect(
                lambda: self._revert_to_system(entry))
        else:
            menu.addAction(tr("删除")).triggered.connect(self._on_delete)
        menu.exec(self.tree.viewport().mapToGlobal(pos))

    @staticmethod
    def _is_editable(entry: ScriptEntry) -> bool:
        """开发模式直接写 system，用户模式只有 local 那份能改"""
        return (entry.file.editable
                or (entry.file.is_system and get_resolver().is_dev_mode()))

    def _copy_to_local(self, entry: ScriptEntry):
        """把系统脚本原样复制成 local 影子，之后才允许编辑

        复制后该文件脱离系统更新（整文件影子），所以要用户明确确认一次。
        """
        ret = QMessageBox.question(
            self, tr("复制到本地"),
            tr("把系统脚本 {name} 复制到本地后才能修改。\n"
               "复制之后这个文件不再跟随系统更新，确定？").format(name=entry.rel_path),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if ret != QMessageBox.StandardButton.Yes:
            return
        try:
            text = entry.path.read_text(encoding="utf-8-sig")
        except OSError as e:
            QMessageBox.warning(self, tr("复制失败"), str(e))
            return
        # force：内容与系统逐字相同，不强制的话 write_entity 会判成空操作
        if self._write(entry.rel_path, text, force=True, layer=LAYER_LOCAL) is None:
            return
        self._changed_any = True
        self._current = None          # 强制按新的 layer 重新加载
        self._reload_list_silent(entry.rel_path)
        self._load_entry(self._entry(entry.rel_path))
        self._set_status(tr("已复制到本地，现在可以编辑"))

    def _revert_to_system(self, entry: ScriptEntry):
        """丢掉 local 影子，回到系统那一份——「复制到本地」的反向操作"""
        target = tr("系统")
        ret = QMessageBox.question(
            self, tr("还原为{target}").format(target=target),
            tr("丢弃 {name} 的本地修改，恢复{target}版本？此操作不可恢复。")
            .format(name=entry.rel_path, target=target),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if ret != QMessageBox.StandardButton.Yes:
            return
        rel = entry.rel_path
        try:
            get_resolver().revert_entity_to_system(wf_rel_path(rel))
        except OSError as e:
            QMessageBox.warning(self, tr("还原失败"), str(e))
            return
        logger.info(f"脚本已还原为{target}: {rel}")
        self._changed_any = True
        self._dirty = False
        self._current = None
        self._reload_list_silent(rel)
        self._load_entry(self._entry(rel))
        self._set_status(tr("已还原为{target}版本").format(target=target))

    def _load_entry(self, entry: ScriptEntry | None):
        self._current = entry
        self.editor.blockSignals(True)
        if entry is None:
            self.editor.setPlainText("")
        else:
            try:
                self.editor.setPlainText(entry.path.read_text(encoding="utf-8-sig"))
            except (OSError, UnicodeError) as e:
                self.editor.setPlainText("")
                self._set_status(tr("读取失败: {e}").format(e=e), error=True)
        self.editor.blockSignals(False)
        self.editor.set_source_path(None if entry is None else entry.path)
        self._refresh_metadata_warning()
        self._dirty = False
        self._pending_trace = None
        self._apply_read_only(entry)
        self._set_status(
            "" if entry is None or self._is_editable(entry)
            else tr("系统脚本只读——右键「复制到本地以修改」后才能编辑"))
        self._refresh_buttons()
        self._metadata_source_text = None
        self._sync_metadata_panel(force=True)

    def _apply_read_only(self, entry: ScriptEntry | None):
        """系统脚本置灰编辑区，并把来源写进状态标签"""
        editable = entry is not None and self._is_editable(entry)
        self.editor.setReadOnly(entry is not None and not editable)
        if entry is None:
            self.lbl_layer.setText("")
            self.lbl_layer.setToolTip("")
            return
        if entry.file.is_system:
            origin = tr("系统") if editable else tr("系统（只读）")
        else:
            origin = tr("本地覆盖系统") if entry.file.overrides_system else tr("本地")
        label = f"{origin} · {entry.path}"
        self.lbl_layer.setText(label)
        self.lbl_layer.setToolTip(label)

    # ─── 状态 ──────────────────────────────────────────

    def _on_text_changed(self):
        self._dirty = True
        self._refresh_buttons()

    def eventFilter(self, watched, event):  # noqa: N802 - Qt override
        # 元数据解析需要扫描整份脚本，不能挂在 textChanged 上。
        # 用户离开代码编辑区时再更新警告，连续输入期间只标记已修改。
        if watched is self.editor and event.type() == QEvent.Type.FocusOut:
            self._refresh_metadata_warning()
        return super().eventFilter(watched, event)

    def _on_code_tab_changed(self, index: int) -> None:
        if self.code_tabs.widget(index) is self.metadata_panel:
            self._sync_metadata_panel()

    def _sync_metadata_panel(self, *, force: bool = False) -> None:
        entry = self._current
        editable = entry is not None and self._is_editable(entry)
        text = self.editor.toPlainText()
        if not force and self._metadata_source_text == text:
            return
        if not force and self.metadata_panel.has_draft():
            answer = QMessageBox.question(
                self, tr("元数据与代码均已修改"),
                tr("代码中的元数据已变化，重新加载会丢弃元数据页尚未应用的修改。重新加载？"),
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            if answer != QMessageBox.StandardButton.Yes:
                return
        self.metadata_panel.load_text(
            text, editable=editable,
            fallback_id=entry.id if entry else "",
        )
        self._metadata_source_text = text
        layer = entry.layer if entry is not None and entry.layer in (LAYER_LOCAL, LAYER_SYSTEM) \
            else (LAYER_SYSTEM if get_resolver().is_dev_mode() else LAYER_LOCAL)
        self.metadata_panel.set_location(
            layer, developer=get_resolver().is_dev_mode(), editable=editable)

    def _on_location_changed(self, _layer: str) -> None:
        if self._current is not None and get_resolver().is_dev_mode():
            self._dirty = True
            self._refresh_buttons()

    def _apply_metadata_text(self, text: str) -> None:
        cursor = self.editor.textCursor()
        self.editor.setPlainText(text)
        cursor.setPosition(min(cursor.position(), len(text)))
        self.editor.setTextCursor(cursor)
        self._refresh_metadata_warning()
        self._metadata_source_text = text
        self.code_tabs.setCurrentWidget(self.editor)

    def _preferences_saved(self) -> None:
        self._changed_any = True
        if self._main is not None:
            reload_configs = getattr(self._main, "_on_refresh_workflows", None)
            if callable(reload_configs):
                reload_configs()

    def _on_workspace_tab_changed(self, index: int) -> None:
        widget = self.workspace_tabs.widget(index)
        if widget is getattr(self, "builtin_panel", None):
            # 切到函数页时重扫：本地脚本可能刚被别的编辑器改过
            self.builtin_panel.reload()
            return
        if widget is self.config_panel and not self.config_panel.dirty:
            self.config_panel._load()

    def _open_local_script(self, rel_path: str, line: int) -> None:
        """内置函数面板的「定位到脚本」：用系统默认编辑器打开本地 .py。

        .py 不是工作流：脚本编辑器的列表、保存与校验整套都建立在 .wf 上，
        把它塞进编辑器会让"存到哪、按什么规则校验"都变含糊。交给外部编辑器
        打开更诚实，状态栏给出准确行号供定位。
        """
        from PyQt6.QtCore import QUrl
        from PyQt6.QtGui import QDesktopServices

        path = get_resolver().local_dir / "workflows" / rel_path
        if not path.is_file():
            self._set_status(tr_label('脚本文件不存在') + rel_path, error=True)
            return
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(path)))
        self._set_status(f"{tr('已用外部编辑器打开')}：{rel_path}:{line}")

    def _refresh_metadata_warning(self) -> None:
        text = self.editor.toPlainText()
        # 点保存会先让编辑器失去焦点，两条路径可能紧接着到达。
        # 同一份内容只解析一次，避免一次操作重复扫描整个文档。
        if text == self._metadata_checked_text:
            return
        problem = metadata_error(text)
        self._metadata_checked_text = text
        if problem:
            self.lbl_metadata.setText(
                tr("⚠ 脚本元数据无法识别，该脚本不会出现在运行列表中：\n")
                + problem)
            self.lbl_metadata.setVisible(True)
        else:
            self.lbl_metadata.clear()
            self.lbl_metadata.setVisible(False)

    def _refresh_buttons(self):
        cur = self._current
        has_text = bool(self.editor.toPlainText().strip())
        editable = cur is not None and self._is_editable(cur)
        # 新建只和“此刻能不能改文件树”有关：运行/录制期间关掉，结束后必须恢复。
        # 以前只在锁定时置灰、从不恢复，跑过一次脚本或录过一次后就永远灰着。
        self.btn_new.setEnabled(not self._locked and not self._recording_active)
        # 系统脚本只读：保存按钮直接关掉，别让用户敲完一屏才发现存不下去
        self.btn_save.setEnabled(self._dirty and (editable or (cur is None and has_text)))
        self.btn_save_as.setEnabled(has_text)
        # 系统脚本属于 system 内容，用户模式下不可删除——不想在日常页看到
        # 请在本工作台的「脚本配置」页取消勾选。
        shadow = (cur is not None and editable
                  and cur.file.overrides_system
                  and not get_resolver().is_dev_mode())
        can_delete = editable and not shadow
        if cur is None or can_delete:
            hint = ""
        elif shadow:
            target = tr("系统")
            hint = tr("这是{target}脚本的本地副本，删不掉；右键还原可丢弃本地修改").format(
                target=target)
        else:
            hint = tr("系统脚本不可删除；不想展示请在「脚本配置」取消勾选")
        self.btn_delete.setEnabled(can_delete)
        self.btn_delete.setToolTip(hint)
        self.btn_check.setEnabled(has_text)
        title = tr("脚本编辑")
        if cur is not None:
            title += f" - {cur.rel_path}" + (" *" if self._dirty else "")
        self.setWindowTitle(title)
        # “写入编辑区域”能不能点取决于当前脚本可不可编辑，随本函数一起刷新
        record = getattr(self, "record", None)
        if record is not None:
            record._refresh_buttons()

    def _set_status(self, text: str, error: bool = False):
        set_status_tone(
            self.lbl_status, text, tone="danger" if error else "success"
        )

    def _confirm_discard(
        self, *, include_config: bool = False, include_record: bool = False,
    ) -> bool:
        config_dirty = bool(
            include_config and getattr(self, "config_panel", None)
            and self.config_panel.dirty
        )
        record_dirty = bool(
            include_record and getattr(self, "record", None)
            and self.record.has_pending_result
        )
        metadata_dirty = self.metadata_panel.has_draft()
        if not self._dirty and not metadata_dirty and not config_dirty and not record_dirty:
            return True
        ret = QMessageBox.question(
            self, tr("放弃修改？"),
            tr("脚本、录制结果或脚本配置有未保存的修改，放弃？"),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        return ret == QMessageBox.StandardButton.Yes

    # ─── 动作 ──────────────────────────────────────────

    def _target_dir(self) -> str:
        """新建 / 另存为落在当前选中文件所在目录，顶层为空串"""
        return self._current.parent if self._current is not None else ""

    def _script_id_error(self, sid: str) -> str | None:
        """新建/另存为的 id 校验：非法、或撞上不可覆盖的系统脚本 → 错误文案。"""
        err = validate_script_id(sid)
        if err:
            return err
        rel = join_rel(self._target_dir(), sid)
        existing = self._entry(rel)
        if existing is not None and not self._is_editable(existing):
            return tr("{rel} 是系统脚本。要改它请在树里右键「复制到本地以修改」。").format(rel=rel)
        return None

    def _confirm_overwrite(self, rel: str) -> bool:
        """目标已存在且可编辑时才问一次；不存在直接放行。"""
        if self._entry(rel) is None:
            return True
        ret = QMessageBox.question(
            self, tr("已存在"),
            tr("脚本 {rel} 已存在，覆盖？").format(rel=rel),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        return ret == QMessageBox.StandardButton.Yes

    def _confirm_new_location(self, rel: str, layer: str) -> bool:
        resolver = get_resolver()
        selected = resolver.local_dir if layer == LAYER_LOCAL else resolver.system_dir
        other = resolver.system_dir if layer == LAYER_LOCAL else resolver.local_dir
        target = selected / wf_rel_path(rel)
        if target.is_file():
            message = tr("{path} 已存在。覆盖该位置的脚本？").format(path=target)
        elif (other / wf_rel_path(rel)).is_file():
            message = (tr("同路径脚本已存在于另一保存位置。新建 local 文件会覆盖其运行效果，继续？")
                       if layer == LAYER_LOCAL else
                       tr("同路径脚本已存在于 local。新建 system 文件后仍由 local 版本生效，继续？"))
        else:
            return True
        return QMessageBox.question(
            self, tr("确认保存位置"), message,
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        ) == QMessageBox.StandardButton.Yes

    def _ask_script_id(self, title: str, default: str = "") -> str | None:
        """问一个 id，返回 workflows 内相对路径（含 .wf）；取消返回 None"""
        from lvjiang.ui.widgets.form_dialog import FormField, ask_form

        parent = self._target_dir()
        hint = tr("保存到 workflows/{dir}").format(dir=f"{parent}/" if parent else "")
        while True:
            values = ask_form(
                self, title,
                [FormField("sid", tr("脚本 id（文件名）"), default,
                           placeholder=tr("Unicode 字母/数字/下划线"),
                           validator=self._script_id_error)],
                hint=hint,
            )
            if values is None:
                return None
            rel = join_rel(parent, values["sid"])
            if self._confirm_overwrite(rel):
                return rel
            default = values["sid"]

    def _on_new(self):
        if not self._confirm_discard():
            return
        from lvjiang.ui.widgets.form_dialog import FormField, ask_form

        parent = self._target_dir()
        hint = tr("保存到 workflows/{dir}；显示名留空则用 id").format(
            dir=f"{parent}/" if parent else "")
        while True:
            fields = [
                FormField("sid", tr("脚本 id（文件名）"),
                          placeholder=tr("Unicode 字母/数字/下划线"),
                          validator=self._script_id_error),
                FormField("name", tr("显示名"), placeholder=tr("留空 = id")),
            ]
            if get_resolver().is_dev_mode():
                fields.insert(0, FormField(
                    "layer", tr("保存位置"), LAYER_SYSTEM,
                    choices=((LAYER_SYSTEM, "system"), (LAYER_LOCAL, "local"))))
            values = ask_form(
                self, tr("新建脚本"),
                fields,
                hint=hint,
            )
            if values is None:
                return
            rel = join_rel(parent, values["sid"])
            if not self._confirm_new_location(rel, values.get("layer", LAYER_LOCAL)):
                continue
            if not self.record.confirm_script_change(rel):
                return
            break
        sid = values["sid"]
        text = new_script_text(values["name"] or sid)
        path = self._write(rel, text, layer=values.get("layer", LAYER_LOCAL))
        if path is None:
            return
        self._changed_any = True
        self._current = None
        self._reload_list_silent(rel)
        self._load_entry(self._entry(rel))
        self._set_status(
            tr("已创建 {path}").format(path=path))

    def _write(self, rel: str, text: str, *, force: bool = False,
               layer: str | None = None) -> Path | None:
        """rel 是 workflows 内相对路径（含 .wf）"""
        try:
            path = get_resolver().write_entity(
                wf_rel_path(rel), text, force=force, layer=layer)
        except (OSError, PermissionError, ValueError) as e:
            QMessageBox.warning(self, tr("保存失败"), str(e))
            return None
        logger.info(f"脚本已写入: {path}")
        return path

    def _on_save(self):
        if self._current is None:
            self._on_save_as()
            return
        if not self._is_editable(self._current):
            self._set_status(
                tr("系统脚本只读——右键「复制到本地以修改」后才能保存"), error=True)
            return
        self._save_to(self._current.rel_path, move=True)

    def _on_save_as(self):
        rel = self._ask_script_id(
            tr("另存为"), default=self._current.id if self._current else "")
        if rel is None or not self.record.confirm_script_change(rel):
            return
        self._save_to(rel, move=False)

    def _save_to(self, rel: str, *, move: bool = False):
        if self.metadata_panel.has_content_draft():
            QMessageBox.warning(
                self, tr("元数据尚未应用"),
                tr("请先在“元数据”页点击“应用到代码”，再保存脚本。"),
            )
            return
        resolver = get_resolver()
        layer = self.metadata_panel.location() if resolver.is_dev_mode() else LAYER_LOCAL
        if layer not in (LAYER_LOCAL, LAYER_SYSTEM):
            QMessageBox.warning(self, tr("保存失败"), tr("无效的保存位置"))
            return
        target_root = resolver.local_dir if layer == LAYER_LOCAL else resolver.system_dir
        target = target_root / wf_rel_path(rel)
        source = self._current.path if self._current is not None else None
        copying = source is not None and source != target
        migrating = move and copying
        if migrating and target.exists():
            answer = QMessageBox.question(
                self, tr("覆盖目标脚本？"),
                tr("目标位置已有 {path}。继续会覆盖目标，并在成功保存后移除原文件。")
                .format(path=target),
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            if answer != QMessageBox.StandardButton.Yes:
                return
        text = self.editor.toPlainText()
        if copying and source is not None and self._current is not None:
            source_layer = self._current.layer
            source_root = ({LAYER_LOCAL: resolver.local_dir,
                            LAYER_SYSTEM: resolver.system_dir}.get(
                                source_layer, resolver.system_dir) / "workflows")
            try:
                copy_trace_dependencies(text, source, target,
                                        source_root, target_root / "workflows")
            except (OSError, ValueError) as exc:
                QMessageBox.warning(self, tr("迁移失败"), str(exc))
                return
        # 保存是用户明确触发的校验边界；同时兼容程序化保存时
        # 编辑器未实际收到 FocusOut 的情况。
        self._refresh_metadata_warning()
        if not text.endswith("\n"):
            text += "\n"
        if self._pending_trace is not None:
            from lvjiang.core.config.mutation_hooks import (
                ACTION_WRITE,
                PIPELINE_SCRIPT,
                AssetMutationEvent,
                emit_mutation,
                has_mutation_listeners,
            )
            from lvjiang.core.input.trace import save_input_trace_bundle
            resolver = get_resolver()
            workflow_root = target_root / "workflows"
            observe = has_mutation_listeners()
            before_data: bytes | None = None
            if observe and target.is_file():
                try:
                    before_data = target.read_bytes()
                except OSError:
                    before_data = None
            try:
                path, trace_path, final_text = save_input_trace_bundle(
                    target, text, self._pending_trace,
                    workflows_root=workflow_root,
                )
            except Exception as e:  # noqa: BLE001
                QMessageBox.warning(self, tr("保存失败"), str(e))
                return
            if observe:
                actual_layer = (
                    LAYER_LOCAL if target_root == resolver.local_dir else LAYER_SYSTEM
                )
                emit_mutation(AssetMutationEvent(
                    pipeline=PIPELINE_SCRIPT,
                    rel_path=wf_rel_path(rel),
                    layer=actual_layer,
                    action=ACTION_WRITE,
                    data=final_text.encode("utf-8"),
                    before_data=before_data,
                    origin="editor",
                    resolver=resolver,
                ))
            logger.info(f"高精度脚本已写入: {path} + {trace_path}")
            text = final_text
            self.editor.blockSignals(True)
            self.editor.setPlainText(final_text.rstrip("\n"))
            self.editor.blockSignals(False)
            self._pending_trace = None
        else:
            written = self._write(rel, text, layer=layer)
            if written is None:
                return
            path = written
        if migrating and source is not None and self._current is not None:
            try:
                resolver.delete_entity(wf_rel_path(self._current.rel_path),
                                       layer=self._current.layer)
            except (OSError, PermissionError) as exc:
                QMessageBox.warning(
                    self, tr("迁移未完成"),
                    tr("已写入目标位置，但无法移除原文件：{error}。请检查两份脚本。")
                    .format(error=exc),
                )
                return
        self._changed_any = True
        self._dirty = False
        self._current = None
        self._reload_list_silent(rel)
        entry = self._entry(rel)
        self._current = entry
        self._apply_read_only(entry)
        self._metadata_source_text = None
        self._sync_metadata_panel(force=True)
        self._refresh_buttons()
        problems = check_syntax(text) or self._validate_on_disk(path)
        if problems:
            self._set_status(tr("已保存 {path}，但校验未通过：\n").format(path=path) + "\n".join(problems), error=True)
        else:
            self._set_status(tr("已保存 {path}，语法与布局引用校验通过").format(path=path))

    def _validate_on_disk(self, path: Path) -> list[str]:
        """有主窗口时用当前布局做完整校验；没有（独立打开）就只报语法"""
        main = self._main
        lm = getattr(main, "_layout_manager", None)
        if lm is None:
            return []
        try:
            layout = lm.load_layout(lm.get_active_layout_key())
        except Exception as e:  # noqa: BLE001
            return [tr("无法加载当前布局做引用校验: {e}").format(e=e)]
        if not layout:
            return [tr("无法加载当前布局做引用校验")]
        user_cfg = getattr(main, "_user_config", None)
        delay_params = getattr(user_cfg, "delay_params", None)
        return validate_with_layout(path, layout, delay_params)

    def _on_delete(self):
        if self._current is None:
            return
        rel = self._current.rel_path
        ret = QMessageBox.question(
            self, tr("删除脚本"),
            tr("删除脚本 {rel}？此操作不可恢复。").format(rel=rel),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.No,
        )
        if ret != QMessageBox.StandardButton.Yes:
            return
        if not self.record.confirm_abandon_result():
            return
        try:
            get_resolver().delete_entity(wf_rel_path(rel))
        except OSError as e:
            QMessageBox.warning(self, tr("删除失败"), str(e))
            return
        logger.info(f"脚本已删除: {rel}")
        self._changed_any = True
        self._current = None
        self._dirty = False
        self._reload_list()
        if self._current is None:
            self._load_entry(None)
        self._set_status(tr("已删除 {rel}").format(rel=rel))

    def _on_check(self):
        text = self.editor.toPlainText()
        meta_problem = metadata_error(text)
        problems = ([meta_problem] if meta_problem else []) + check_syntax(text)
        if problems:
            self._set_status("\n".join(problems), error=True)
        else:
            self._set_status(tr("语法检查通过（保存后会再做布局引用校验）"))

    # ─── 录制面板用的编辑器接口 ───────────────────────

    def recording_target_id(self) -> str:
        return self._current.rel_path if self._current is not None else ""

    def can_accept_recording(self, target_id: str = "") -> bool:
        cur = self._current
        return bool(
            cur is not None and self._is_editable(cur)
            and (not target_id or cur.rel_path == target_id)
            and self._pending_trace is None
            and not self.editor.isReadOnly()
        )

    def begin_recording(self) -> None:
        self._recording_active = True
        self.code_tabs.setCurrentWidget(self.record)
        for page in (self.editor, self.metadata_panel):
            self.code_tabs.setTabEnabled(self.code_tabs.indexOf(page), False)
        self.tree.setEnabled(False)
        self.editor.setReadOnly(True)
        self.workspace_tabs.setTabEnabled(
            self.workspace_tabs.indexOf(self.config_panel), False)
        for button in (self.btn_new, self.btn_save, self.btn_save_as, self.btn_delete):
            button.setEnabled(False)

    def end_recording(self) -> None:
        self._recording_active = False
        for page in (self.editor, self.metadata_panel):
            self.code_tabs.setTabEnabled(self.code_tabs.indexOf(page), True)
        self.tree.setEnabled(True)
        self.workspace_tabs.setTabEnabled(
            self.workspace_tabs.indexOf(self.config_panel), True)
        self._apply_read_only(self._current)
        self._refresh_buttons()

    def accept_recording(self, dsl: str, trace, target_id: str = "") -> bool:
        if not self.can_accept_recording(target_id):
            return False
        self.insert_statement(dsl.rstrip())
        self._pending_trace = trace
        self._dirty = True
        self.code_tabs.setCurrentWidget(self.editor)
        self.editor.setFocus()
        self._refresh_buttons()
        return True

    # ─── 调试面板用的编辑器接口 ─────────────────────────

    def insert_text(self, text: str) -> None:
        """光标处插入（画布取点/取色/取区域的落点）"""
        cursor = self.editor.textCursor()
        cursor.insertText(text)
        self.editor.setTextCursor(cursor)
        self.editor.setFocus()

    def insert_statement(self, text: str) -> None:
        """按语句插入：光标所在行前面已有内容时先换行，保持缩进与当前行一致"""
        cursor = self.editor.textCursor()
        block = cursor.block()
        block_text = block.text()
        col = cursor.positionInBlock()
        indent = block_text[: len(block_text) - len(block_text.lstrip())]
        body = "\n".join((indent + ln) if i and ln else ln for i, ln in enumerate(text.split("\n")))
        if col > 0 and block_text[:col].strip():
            body = "\n" + indent + body      # 行内已有内容：另起一行
        # 行尾且后面还有行：借用已有的换行；否则自己补一个
        at_line_end = col == len(block_text)
        if not (at_line_end and block.next().isValid() and col > 0):
            body += "\n"
        cursor.insertText(body)
        self.editor.setTextCursor(cursor)
        self.editor.setFocus()

    def script_text(self) -> str:
        return self.editor.toPlainText()

    def highlight_line(self, line_no: int | None) -> None:
        """高亮当前执行行（None 清除）并滚到可见"""
        self.editor.set_execution_line(line_no)
        if line_no is None or line_no <= 0:
            return
        block = self.editor.document().findBlockByNumber(line_no - 1)
        if not block.isValid():
            return
        cur = QTextCursor(block)
        self.editor.setTextCursor(cur)
        self.editor.ensureCursorVisible()

    def set_locked(self, locked: bool) -> None:
        """运行期间编辑器只读——行号变了高亮就对不上"""
        self._locked = locked
        self.editor.set_navigation_enabled(not locked)
        self.tree.setEnabled(not locked)
        if locked:
            self.editor.setReadOnly(True)
            for b in (self.btn_new, self.btn_save, self.btn_save_as, self.btn_delete):
                b.setEnabled(False)
        else:
            # 别无脑放开只读——系统脚本解锁后仍应是只读的
            self._apply_read_only(self._current)
            self._refresh_buttons()

    # ─── 关闭 ──────────────────────────────────────────

    @property
    def changed(self) -> bool:
        return self._changed_any

    def _escape_needs_confirmation(self) -> bool:
        """没有未保存内容、也没在录制时，Esc 直接关，不再多问一句。"""
        config_dirty = bool(
            getattr(self, "config_panel", None) and self.config_panel.dirty)
        record = getattr(self, "record", None)
        recording = record is not None and (
            record.is_recording
            or (bool(record.text_edit.toPlainText().strip()) and not record._preserved))
        return self._dirty or self.metadata_panel.has_draft() or config_dirty or recording

    def closeEvent(self, event):  # noqa: N802 — Qt 虚函数
        if self.record.is_recording:
            self.record._stop_recording()
        if not self._confirm_discard(include_config=True, include_record=True):
            event.ignore()
            return
        self.record.stop_f12_hotkey()
        self.record.cleanup_host_hooks()
        self.debug.shutdown()
        super().closeEvent(event)

    def reject(self):
        if self.record.is_recording:
            self.record._stop_recording()
        if not self._confirm_discard(include_config=True, include_record=True):
            return
        self.record.stop_f12_hotkey()
        self.record.cleanup_host_hooks()
        self.debug.shutdown()
        super().reject()
