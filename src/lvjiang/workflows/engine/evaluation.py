"""条件求值与变量解析 Mixin"""

from typing import Any

from loguru import logger

from ...core.layout.coord_types import CoordRef, Offset, RectCoordRef, to_offset
from ...core.layout.models import FoundRegion
from ..builtins._coerce import to_number
from ..grammar import (
    And,
    ArithOp,
    Contains,
    EntityRef,
    Equals,
    FieldAccess,
    FuncCall,
    GreaterEqual,
    GreaterThan,
    InList,
    IsEmpty,
    KeywordRef,
    Label,
    LessEqual,
    LessThan,
    Literal,
    Not,
    NotEqual,
    NumericEqual,
    Or,
    SubsceneEntityRef,
    VarRef,
)
from ..grammar.ast_nodes import TupleLiteral
from ..runtime_layout import require_enabled
from ._host import _EngineMixinBase
from .signals import WorkflowUserError

# 数值相等容差：== / != 对数值统一用容差比较，避免浮点误差。
_NUM_EQ_EPSILON = 1e-9


class _EvalMixin(_EngineMixinBase):
    """条件求值 / 变量与表达式解析 / 坐标与工具方法"""

    # ─── 条件求值 ─────────────────────────────────────────

    @staticmethod
    def _str_or_empty(val) -> str:
        """将值转为字符串，null 视为空字符串"""
        return "" if val is None else str(val)

    def _equal_numeric_or_text(self, left, right) -> bool:
        """== / !=：按类型判等。

        - 两个字符串：精确比较
        - 布尔：只与布尔相等（``$flag == 1`` 为假）
        - null：只与 null 相等（``null == 0`` / ``null == ""`` 均为假）
        - 其余可转数字时用容差比较（OCR 读出的 "3" 与数字 3 视为相等）
        - 类型不可比：不相等

        布尔和 null 必须在数值分支**之前**判掉：``to_number`` 刻意拒绝布尔
        （bool ⊂ int），null 也没有数值形态，两者落到数值分支都会被当成
        「不可比」→ 恒假，再经 ``!=`` 的取反变成恒真。此前
        ``$flag == false`` 恒假、``$x != null`` 恒真就是这么来的。
        """
        left_value = self._resolve(left)
        right_value = self._resolve(right)
        return self._equal_values(left_value, right_value)

    def _equal_values(self, left_value, right_value) -> bool:
        """比较已求值的值，供 ==、!= 和 in 使用同一套规则。"""
        if isinstance(left_value, str) and isinstance(right_value, str):
            return left_value == right_value
        if isinstance(left_value, bool) or isinstance(right_value, bool):
            return left_value is right_value
        if left_value is None or right_value is None:
            return left_value is right_value
        left_number = self._to_number(left_value)
        right_number = self._to_number(right_value)
        if left_number is not None and right_number is not None:
            return abs(left_number - right_number) < _NUM_EQ_EPSILON
        return False

    def _eval_condition(self, node) -> bool:
        """递归求值条件表达式 AST 节点"""
        match node:
            case Contains():
                left = self._resolve(node.left)
                right = self._resolve(node.right)
                if right is None or (isinstance(right, str) and not right.strip()):
                    raise WorkflowUserError("contains 右侧不能为空，请提供非空查找文本")
                # 左侧 null 没有可供查找的文本；0 / false / "" 仍是合法左值。
                if left is None:
                    return False
                return str(right) in self._str_or_empty(left)
            case Equals():
                left = self._resolve(node.left)
                right = self._resolve(node.right)
                return self._str_or_empty(left) == self._str_or_empty(right)
            case InList():
                left = self._resolve(node.left)
                return any(
                    self._equal_values(left, self._resolve(item))
                    for item in node.right
                )
            case IsEmpty():
                return self._is_empty(self._resolve(node.expr))
            case GreaterThan():
                num_left = self._resolve_arith(node.left)
                num_right = self._resolve_arith(node.right)
                return num_left > num_right if num_left is not None and num_right is not None else False
            case LessThan():
                num_left = self._resolve_arith(node.left)
                num_right = self._resolve_arith(node.right)
                return num_left < num_right if num_left is not None and num_right is not None else False
            case GreaterEqual():
                num_left = self._resolve_arith(node.left)
                num_right = self._resolve_arith(node.right)
                return num_left >= num_right if num_left is not None and num_right is not None else False
            case LessEqual():
                num_left = self._resolve_arith(node.left)
                num_right = self._resolve_arith(node.right)
                return num_left <= num_right if num_left is not None and num_right is not None else False
            case NotEqual():
                return not self._equal_numeric_or_text(node.left, node.right)
            case NumericEqual():
                return self._equal_numeric_or_text(node.left, node.right)
            case Not():
                return not self._eval_condition(node.operand)
            case And():
                return self._eval_condition(node.left) and self._eval_condition(node.right)
            case Or():
                return self._eval_condition(node.left) or self._eval_condition(node.right)
            case VarRef():
                # 条件中的 $var → truthy 检查
                val = self.variables.get(node.name)
                return bool(val)
            case FieldAccess():
                # 条件中的 $var.field / $var.[key] → truthy 检查
                val = self._eval_field_raw(node)
                return bool(val)
            case FuncCall():
                # 条件中的 func_call → 调用函数并做 truthy 检查
                val = self._call_func(node)
                return bool(val)
            case _:
                # 普通表达式在布尔上下文中按其运行时值判断。
                return bool(self._resolve(node))

    @staticmethod
    def _is_empty(value) -> bool:
        """is_empty：只问「有没有内容」，不把「值是零」也算进来。

        三种"空"各有专属问法，互不重叠：

        - 完全没有值 → ``== null``
        - 有字符串但没内容 → ``is_empty``（trim 后为空）
        - 有值且为零 → ``== 0``

        所以数字和布尔**永远不为空**：``0`` 与 ``false`` 是"有值且为零/假"，
        不是"没读到东西"。此前实现是 ``not left``，把它们一并算空只是 Python
        真值性的副产品，没有任何需求驱动——随包工作流的 6 处 is_empty 全部
        作用在字符串、空串哨兵或集合上。
        """
        if value is None:
            return True
        if isinstance(value, bool):
            return False          # bool ⊂ int，必须先于数字判掉
        if isinstance(value, (int, float)):
            return False
        if isinstance(value, str):
            return value.strip() == ""
        if isinstance(value, (list, tuple, dict, set)):
            return len(value) == 0
        return not value          # 其他对象沿用真值性

    @staticmethod
    def _to_number(val):
        """将值转为数值，失败时返回 None（委托公共实现）"""
        return to_number(val)

    @staticmethod
    def _field_path(node) -> str:
        """生成字段访问路径的调试描述：$ring.affix_1.value → 'ring.affix_1.value'
        支持 VarRef / KeywordRef 作为根。
        """
        # 裸变量/关键字直接返回名称
        if isinstance(node, VarRef):
            return node.name
        if isinstance(node, KeywordRef):
            return node.name
        parts = []
        current = node
        while isinstance(current, FieldAccess):
            fn = current.field_name
            if isinstance(fn, VarRef):
                parts.append(f"${fn.name}")
            elif isinstance(fn, KeywordRef):
                parts.append(fn.name)
            elif isinstance(fn, Literal):
                parts.append(f'"{fn.value}"')
            else:
                parts.append(str(fn))
            current = current.root
        if isinstance(current, VarRef):
            parts.append(current.name)
        elif isinstance(current, KeywordRef):
            parts.append(current.name)
        return ".".join(reversed(parts))

    def _eval_field_access(self, node: FieldAccess) -> str:
        """求值字段访问链：$var.f1.f2.f3 → 逐层遍历，返回字符串"""
        val = self._eval_field_raw(node)
        return "" if val is None else str(val)

    def _eval_var_or_field(self, node) -> str:
        """求值变量或字段访问：支持 VarRef 和 FieldAccess"""
        if isinstance(node, VarRef):
            val = self.variables.get(node.name)
            return "" if val is None else str(val)
        elif isinstance(node, FieldAccess):
            return self._eval_field_access(node)
        return ""

    def _eval_field_raw(self, node: FieldAccess):
        """求值字段访问链，返回原始值（dict/int/float/str 等）

        中间层返回 dict/list 以便继续链式访问，叶子层返回具体值。
        root 支持 VarRef / KeywordRef / FieldAccess。
        field_name 支持四种类型：
          str      → 静态 dict key（裸 NAME）
          VarRef   → 动态 key（变量解析后查 dict / 按 index 取 list）
          Literal  → 静态字面量 key（来自 $var."key" 或 $var.[key]）
          KeywordRef → 关键字引用（嵌套 session/context 访问）
        """
        # 先解析 root
        if isinstance(node.root, VarRef):
            current = self.variables.get(node.root.name)
        elif isinstance(node.root, KeywordRef):
            current = self._resolve(node.root)
        elif isinstance(node.root, FieldAccess):
            current = self._eval_field_raw(node.root)
        else:
            return ""

        # 解析当前层 key
        if isinstance(node.field_name, str):
            key = node.field_name
        elif isinstance(node.field_name, VarRef):
            key = self.variables.get(node.field_name.name, "")
        elif isinstance(node.field_name, Literal):
            key = node.field_name.value
        elif isinstance(node.field_name, KeywordRef):
            # field_access.session / field_access.context（罕见但合法）
            return self._resolve(node.field_name)
        else:
            return ""

        # dict 按 key 取
        if isinstance(current, FoundRegion):
            if isinstance(key, str) and key in {"x_ratio", "y_ratio", "w_ratio", "h_ratio", "text"}:
                return getattr(current, key)
            return None
        if isinstance(current, RectCoordRef):
            if isinstance(key, str) and key in {"x_ratio", "y_ratio", "w_ratio", "h_ratio"}:
                return getattr(current, key)
            return None
        if isinstance(current, dict):
            if key in current:
                return current[key]
            # int/float key 隐式转 str 查找（匹配 scan 结果的 str key）
            if isinstance(key, (int, float)):
                return current.get(str(key))
            return None
        # list 按 index 取（key 需为整数）
        if isinstance(current, list):
            try:
                idx = int(key)
                return current[idx] if 0 <= idx < len(current) else None
            except (ValueError, TypeError):
                return None
        # str 类型不支持字段访问（by 子句返回 str，用户误用 .field 时应报错）
        if isinstance(current, str):
            var_desc = self._field_path(node)
            raise WorkflowUserError(
                f"${var_desc} 的值是字符串类型（{current!r}），"
                f"不能使用 .{key} 访问字段。"
                f"by 子句返回的是字段名（str），不是 dict。"
            )
        return None

    # ─── 变量解析 ─────────────────────────────────────────

    def _resolve(self, node) -> Any:
        """解析表达式节点为运行时值

        VarRef → 查变量表（找不到返回 None 即 null）
        KeywordRef → 返回 session/context 字典引用
        Literal → 直接返回值
        FieldAccess → 逐层遍历字典/列表
        ArithOp → 算术表达式求值
        EntityRef → 布局查询返回 CoordRef
        int/float → 直接返回（来自 grammar number 规则）
        str/Token → 直接返回字符串（来自 grammar STRING）
        list 类型变量原样返回（支持 for 迭代）
        """
        match node:
            case VarRef():
                return self.variables.get(node.name)  # 未定义 → None（null）
            case KeywordRef():
                if node.name == "session":
                    return self.session
                if node.name == "context":
                    return self.context
                return {}
            case Literal():
                return node.value
            case FieldAccess():
                return self._eval_field_raw(node)
            case ArithOp():
                return self._eval_arith(node)
            case FuncCall():
                return self._call_func(node)
            case (Contains() | Equals() | InList() | IsEmpty()
                  | GreaterThan() | LessThan() | GreaterEqual() | LessEqual()
                  | NotEqual() | NumericEqual() | Not() | And() | Or()):
                return self._eval_condition(node)
            case EntityRef():
                return self._resolve_entity_ref(node)
            case SubsceneEntityRef():
                from ..runtime_layout import resolve_subscene_entity
                return resolve_subscene_entity(
                    self._layout, str(self._resolve(node.scene)),
                    str(self._resolve(node.reference)),
                    str(self._resolve(node.entity))).to_coord_ref()
            case TupleLiteral():
                return self._resolve_tuple(node)
            case int() | float():
                return node
            case str():
                return node  # STRING token 已解包为 str
            case dict():
                return {k: self._resolve(v) for k, v in node.items()}
            case list():
                return [self._resolve(item) for item in node]
            case _:
                return None

    def _resolve_tuple(self, node: TupleLiteral):
        """元组字面量：(x, y) → tuple；(x, y, w, h) 全数值 → RectCoordRef（画布框出的区域）"""
        vals = tuple(self._resolve(e) for e in node.elements)
        if len(vals) == 4 and all(isinstance(v, (int, float)) and not isinstance(v, bool) for v in vals):
            x, y, w, h = (float(v) for v in vals)
            return RectCoordRef(cx=x + w / 2, cy=y + h / 2, w=w, h=h)
        return vals

    def _resolve_entity_ref(self, node: EntityRef) -> CoordRef:
        """EntityRef → 布局查询 → CoordRef

        [scene].[region] → RectCoordRef（region 中心 + w/h）
        [scene].[point]  → CircleCoordRef（point 中心 + r）
        [scene].[panel]  → RectCoordRef（panel 中心 + w/h）
        """
        scene = node.scene
        entity = node.entity

        # 查 region
        for r in self._layout.get_scene_regions(scene):
            if r.key == entity:
                require_enabled(r, str(scene), "region")
                return r.to_coord_ref()

        # 查 point
        for p in self._layout.get_scene_points(scene):
            if p.key == entity:
                require_enabled(p, str(scene), "point")
                return p.to_coord_ref()

        # 查 panel
        for pnl in self._layout.get_scene_panels(scene):
            if pnl.key == entity:
                require_enabled(pnl, str(scene), "panel")
                return pnl.to_coord_ref()

        from .signals import WorkflowUserError
        raise WorkflowUserError(
            f"表达式引用 [{scene}].[{entity}] 未在布局中定义（region/point/panel 均未找到）"
        )

    def _resolve_arith(self, node) -> int | float | None:
        """解析算术表达式右侧为数值（用于条件比较）

        支持：int/float 字面量、VarRef、FieldAccess、ArithOp
        """
        if isinstance(node, (int, float)):
            return node
        val = self._resolve(node)
        return self._to_number(val)

    def _eval_arith(self, node: ArithOp) -> int | float | str | CoordRef | Offset:
        """求值算术表达式节点

        保持 int/float 类型：int+int→int，int+float→float，除法始终为 float。
        null 操作数视为 0（int）。**除数为 0 直接报错**：给一个 0.0 会把算错的
        除数伪装成合法结果，后续判断、计数与坐标全部静默偏掉。
        `+` 运算符：任一侧为 str 则走字符串拼接。
        CoordRef/Offset 运算：委托 _eval_coord_arith。
        """
        # 先解析两侧操作数（不做数值转换）
        left_raw = self._resolve(node.left)
        right_raw = self._resolve(node.right)

        # tuple → Offset 隐式转换
        if isinstance(left_raw, tuple) and len(left_raw) == 2:
            left_raw = to_offset(left_raw)
        if isinstance(right_raw, tuple) and len(right_raw) == 2:
            right_raw = to_offset(right_raw)

        # FoundRegion / Region / Point / Panel → CoordRef 隐式转换
        # （find 产出的 FoundRegion、布局模型对象均可直接参与坐标运算）
        if hasattr(left_raw, 'to_coord_ref') and not isinstance(left_raw, (CoordRef, Offset)):
            left_raw = left_raw.to_coord_ref()
        if hasattr(right_raw, 'to_coord_ref') and not isinstance(right_raw, (CoordRef, Offset)):
            right_raw = right_raw.to_coord_ref()

        # CoordRef / Offset 运算分支
        if isinstance(left_raw, (CoordRef, Offset)) or isinstance(right_raw, (CoordRef, Offset)):
            return self._eval_coord_arith(node.op, left_raw, right_raw)

        # `+` 运算符：任一侧为 str → 字符串拼接
        if node.op == "+":
            if isinstance(left_raw, str) or isinstance(right_raw, str):
                left_str = left_raw if left_raw is not None else ""
                right_str = right_raw if right_raw is not None else ""
                return str(left_str) + str(right_str)

        # 数值运算
        left = self._to_number(left_raw)
        right = self._to_number(right_raw)
        # null 操作数视为 0（int）
        if left is None:
            left = 0
        if right is None:
            right = 0
        match node.op:
            case "+":
                return left + right
            case "-":
                return left - right
            case "*":
                return left * right
            case "/":
                if right == 0:
                    raise WorkflowUserError(
                        f"数值运算不合法: {left} / 0。请检查除数变量是否可能为 0")
                return left / right
            case _:
                logger.warning(f"未知算术运算符: {node.op}")
                return 0.0

    def _eval_coord_arith(self, op: str, left, right) -> CoordRef | Offset:
        """CoordRef / Offset 算术运算

        合法运算：
        - CoordRef + Offset → CoordRef（保持子类）
        - CoordRef - Offset → CoordRef（保持子类）
        - CoordRef - CoordRef → Offset（隐式降级）
        - Offset + Offset → Offset
        - Offset - Offset → Offset
        - Offset * n / Offset / n → Offset
        """
        match op:
            case "+":
                if isinstance(left, CoordRef) and isinstance(right, Offset):
                    return left + right
                if isinstance(left, Offset) and isinstance(right, CoordRef):
                    return right + left
                if isinstance(left, Offset) and isinstance(right, Offset):
                    return left + right
            case "-":
                if isinstance(left, CoordRef) and isinstance(right, Offset):
                    return left - right
                if isinstance(left, CoordRef) and isinstance(right, CoordRef):
                    return left - right
                if isinstance(left, Offset) and isinstance(right, Offset):
                    return left - right
            case "*":
                if isinstance(left, Offset) and isinstance(right, (int, float)):
                    return left * right
                if isinstance(left, (int, float)) and isinstance(right, Offset):
                    return right * left
            case "/":
                if isinstance(left, Offset) and isinstance(right, (int, float)):
                    if right == 0:
                        # 除 0 在类型层已经会抛 ZeroDivisionError，这里换成用户
                        # 能看懂的报错：偏移量除以 0 只会得到一个错误的方向，
                        # 静默当成零偏移就是「看着跑完了、其实点错地方」。
                        raise WorkflowUserError(
                            "坐标运算不合法: Offset / 0。请检查步数或比例变量")
                    return left / right
        left_desc = type(left).__name__ if left is not None else "null"
        right_desc = type(right).__name__ if right is not None else "null"
        raise WorkflowUserError(
            f"坐标运算不合法: {left_desc} {op} {right_desc}。"
            f"合法运算: CoordRef±Offset, CoordRef-CoordRef, Offset±Offset, Offset*数, Offset/数"
        )

    def _resolve_param(self, node) -> str:
        """解析 click/scan 参数

        VarRef → 变量优先，回退字面量
        Literal → 直接返回
        """
        return self._resolve(node)

    def _resolve_var_name(self, node) -> str:
        """提取变量名（用于 scan as / collect_as 等赋值目标）"""
        if isinstance(node, VarRef):
            return node.name
        return str(node)

    def _resolve_duration(self, node) -> float | tuple[float, float]:
        """解析拖拽时长：Literal → float，list[Literal] → tuple，VarRef → 数值或二元 tuple"""
        if isinstance(node, list):
            return (float(node[0].value), float(node[1].value))
        if isinstance(node, Literal):
            return float(node.value)
        if isinstance(node, VarRef):
            value = self.variables.get(node.name)
            if isinstance(value, tuple) and len(value) == 2:
                return (float(value[0]), float(value[1]))
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                raise WorkflowUserError(
                    f"drag duration ${node.name} 不是数值或二元区间: {value!r}")
            return float(value)
        return float(node)

    def _coord_ratio_to_screen(self, rx: float, ry: float) -> tuple[int, int]:
        """画布归一化坐标 (rx, ry) → 屏幕绝对坐标

        与 _region_to_screen / _point_to_screen 同源的坐标转换链：
        屏幕 = 窗口偏移 + 画布原点 + 归一化比例 × 画布尺寸。
        窗口缩放/移动后回放仍准确。
        """
        w, h = self._capture.get_capture_size()
        canvas = self._layout.get_canvas()
        canvas_px_x = canvas.x_ratio * w
        canvas_px_y = canvas.y_ratio * h
        canvas_px_w = canvas.w_ratio * w
        canvas_px_h = canvas.h_ratio * h
        cx = canvas_px_x + rx * canvas_px_w
        cy = canvas_px_y + ry * canvas_px_h
        return int(self._window_left + cx), int(self._window_top + cy)

    # ─── coord_meta 查找 ─────────────────────────────────────

    def _find_region_in_coord_meta(self, key: str):
        """在所有 coord_meta 条目中查找 key 对应的 Region

        scan/recognize 会将 {key: Region} 存入 coord_meta，
        此方法遍历所有条目，找到第一个匹配的 Region。
        """
        for _var_name, region_map in self._coord_meta.items():
            if isinstance(region_map, dict) and key in region_map:
                return region_map[key]
        return None

    # ─── 工具 ─────────────────────────────────────────────

    @staticmethod
    def _build_label_index(stmts: list) -> dict[str, int]:
        """预扫描语句列表，建立 label → 索引 映射"""
        index = {}
        for i, stmt in enumerate(stmts):
            if isinstance(stmt, Label):
                index[stmt.name] = i
        return index

    @staticmethod
    def _cond_desc(node) -> str:
        """条件的调试描述"""
        match node:
            case Contains():
                return f"{_EvalMixin._field_path(node.left)} contains {node.right}"
            case Equals():
                return f"{_EvalMixin._field_path(node.left)} equals {node.right}"
            case InList():
                return f"{_EvalMixin._field_path(node.left)} in [...]"
            case IsEmpty():
                return f"{_EvalMixin._field_path(node.expr)} is_empty"
            case GreaterThan():
                return f"{_EvalMixin._field_path(node.left)} > {node.right}"
            case LessThan():
                return f"{_EvalMixin._field_path(node.left)} < {node.right}"
            case GreaterEqual():
                return f"{_EvalMixin._field_path(node.left)} >= {node.right}"
            case LessEqual():
                return f"{_EvalMixin._field_path(node.left)} <= {node.right}"
            case NotEqual():
                return f"{_EvalMixin._field_path(node.left)} != {node.right}"
            case NumericEqual():
                return f"{_EvalMixin._field_path(node.left)} == {node.right}"
            case Not():
                return f"not ({_EvalMixin._cond_desc(node.operand)})"
            case And():
                return f"({_EvalMixin._cond_desc(node.left)} and {_EvalMixin._cond_desc(node.right)})"
            case Or():
                return f"({_EvalMixin._cond_desc(node.left)} or {_EvalMixin._cond_desc(node.right)})"
            case VarRef():
                return f"[{node.name}]"
            case FieldAccess():
                return f"[{_EvalMixin._field_path(node)}]"
            case _:
                return str(type(node).__name__)
