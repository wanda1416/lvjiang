"""纯 DSL 条件求值与数值比较工具（无引擎/内置函数依赖）。

供 ``workflows.engine.evaluation`` 与 ``workflows.param_require`` 共用，保证
``require`` 参数依赖与工作流正文的条件判定语义完全一致。
"""

from __future__ import annotations

import math
from collections.abc import Callable
from typing import Any

from ..errors import WorkflowUserError
from .ast_nodes import (
    And,
    Contains,
    Equals,
    GreaterEqual,
    GreaterThan,
    InList,
    IsEmpty,
    LessEqual,
    LessThan,
    Not,
    NotEqual,
    NumericEqual,
    Or,
    VarRef,
)

# 数值相等容差：== / != 对数值统一用容差比较，避免浮点误差。
NUM_EQ_EPSILON = 1e-9


def to_number(val: Any) -> int | float | None:
    """将值转为数值，失败时返回 None。

    - bool → None（Python 中 bool ⊂ int，需先拦截）
    - int/float → 直接返回（非有限值同样返回 None）
    - 字符串：含小数点 → float，否则 → int
    - 其他类型、转换失败或超出有限范围 → None
    """
    if isinstance(val, bool):
        return None
    if isinstance(val, (int, float)):
        return val if math.isfinite(val) else None
    try:
        s = str(val)
        f = float(s)
        if not math.isfinite(f):
            return None
        if "." not in s and f.is_integer():
            return int(f)
        return f
    except (ValueError, TypeError):
        return None


def str_or_empty(val: Any) -> str:
    """将值转为字符串，null 视为空字符串。"""
    return "" if val is None else str(val)


def is_empty_value(value: Any) -> bool:
    """is_empty：只问「有没有内容」，不把「值是零」也算进来。"""
    if value is None:
        return True
    if isinstance(value, bool):
        return False
    if isinstance(value, (int, float)):
        return False
    if isinstance(value, str):
        return value.strip() == ""
    if isinstance(value, (list, tuple, dict, set)):
        return len(value) == 0
    return not value


def equal_values(left_value: Any, right_value: Any) -> bool:
    """比较已求值的值，供 ==、!= 和 in 使用同一套规则。"""
    if isinstance(left_value, str) and isinstance(right_value, str):
        return left_value == right_value
    if isinstance(left_value, bool) or isinstance(right_value, bool):
        return left_value is right_value
    if left_value is None or right_value is None:
        return left_value is right_value
    left_number = to_number(left_value)
    right_number = to_number(right_value)
    if left_number is not None and right_number is not None:
        return abs(left_number - right_number) < NUM_EQ_EPSILON
    return False


def eval_pure_condition(
    node: Any,
    resolve_fn: Callable[[Any], Any],
    *,
    resolve_arith_fn: Callable[[Any], int | float | None] | None = None,
    fallback_fn: Callable[[Any], bool] | None = None,
) -> bool:
    """递归求值纯条件 AST 节点，不依赖工作流引擎实例。"""
    arith_fn = resolve_arith_fn or (lambda expr: to_number(resolve_fn(expr)))

    def _eval(cur: Any) -> bool:
        match cur:
            case Contains():
                left = resolve_fn(cur.left)
                right = resolve_fn(cur.right)
                if right is None or (isinstance(right, str) and not right.strip()):
                    raise WorkflowUserError("contains 右侧不能为空，请提供非空查找文本")
                if left is None:
                    return False
                return str(right) in str_or_empty(left)
            case Equals():
                left = resolve_fn(cur.left)
                right = resolve_fn(cur.right)
                return str_or_empty(left) == str_or_empty(right)
            case InList():
                left = resolve_fn(cur.left)
                return any(
                    equal_values(left, resolve_fn(item))
                    for item in cur.right
                )
            case IsEmpty():
                return is_empty_value(resolve_fn(cur.expr))
            case GreaterThan():
                num_left = arith_fn(cur.left)
                num_right = arith_fn(cur.right)
                return (
                    num_left > num_right
                    if num_left is not None and num_right is not None
                    else False
                )
            case LessThan():
                num_left = arith_fn(cur.left)
                num_right = arith_fn(cur.right)
                return (
                    num_left < num_right
                    if num_left is not None and num_right is not None
                    else False
                )
            case GreaterEqual():
                num_left = arith_fn(cur.left)
                num_right = arith_fn(cur.right)
                return (
                    num_left >= num_right
                    if num_left is not None and num_right is not None
                    else False
                )
            case LessEqual():
                num_left = arith_fn(cur.left)
                num_right = arith_fn(cur.right)
                return (
                    num_left <= num_right
                    if num_left is not None and num_right is not None
                    else False
                )
            case NotEqual():
                return not equal_values(resolve_fn(cur.left), resolve_fn(cur.right))
            case NumericEqual():
                return equal_values(resolve_fn(cur.left), resolve_fn(cur.right))
            case Not():
                return not _eval(cur.operand)
            case And():
                return _eval(cur.left) and _eval(cur.right)
            case Or():
                return _eval(cur.left) or _eval(cur.right)
            case VarRef():
                return bool(resolve_fn(cur))
            case _:
                if fallback_fn is not None:
                    return fallback_fn(cur)
                return bool(resolve_fn(cur))

    return _eval(node)
