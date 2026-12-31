"""内置函数 - 通用工具（字符串、字典、列表、范围、时间）"""

import random

from loguru import logger

from ._registry import builtin_func

#: 本模块函数的缺省分组；concat 归字符串、clock/datetime 归时间，逐个覆盖
GROUP = "字典/列表操作"


# ─── 字符串 ─────────────────────────────────────────────

@builtin_func(
    "concat",
    group="字符串处理",
    params={
        "*args": "依次拼接的值，null 视为空串",
    },
    returns="str",
)
def _concat(*args) -> str:
    """拼接多个参数为字符串

    null 参数视为空字符串，与字符串上下文行为一致。

    .wf 用法:
        log concat("当前数据: ", $dict.key)
        eval $msg = concat("结果: ", $var, " 完成")
    """
    return "".join("" if arg is None else str(arg) for arg in args)


# ─── 范围 ───────────────────────────────────────────────

@builtin_func(
    "range",
    params={
        "*args": "参数形式 (end) 或 (start, end)，闭区间",
    },
    returns="list[int]",
)
def _range(*args) -> list:
    """生成整数范围列表（闭区间）

    .wf 用法:
        eval $list = range(1, 100)     # [1, 2, ..., 100]
        for i in range(1, 5)           # 迭代 1, 2, 3, 4, 5
            ...
        end

    参数:
        range(end)        → [1, 2, ..., end]
        range(start, end) → [start, start+1, ..., end]
    """
    if len(args) == 1:
        end = int(args[0])
        return list(range(1, end + 1))
    elif len(args) == 2:
        start = int(args[0])
        end = int(args[1])
        return list(range(start, end + 1))
    else:
        raise ValueError(f"range() 需要 1-2 个参数，收到 {len(args)} 个")


# ─── 字典 ───────────────────────────────────────────────

@builtin_func(
    "count_nonempty",
    params={
        "scan_result": "识别结果字典",
        "*args": "其余参数忽略",
    },
    returns="int",
)
def _count_nonempty(scan_result, *args) -> int:
    """统计非空项数量

    - dict: 统计非空值字段数量（空字符串/纯空白不计）
    - list: 统计元素数量
    - 其他: 返回 0

    .wf 用法:
        eval n = count_nonempty($result)
        eval n = count_nonempty($list)
    """
    if isinstance(scan_result, list):
        return len(scan_result)
    if not isinstance(scan_result, dict):
        return 0
    return sum(1 for v in scan_result.values() if v and str(v).strip())


@builtin_func(
    "contains",
    params={
        "scan_result": "识别结果字典",
        "*args": "要查找的文本",
    },
    returns="bool",
)
def _contains(scan_result: dict, *args) -> bool:
    """检查 scan 结果中是否有任意字段包含指定文本

    .wf 用法: contains(result, "调律")
    """
    if not isinstance(scan_result, dict) or not args:
        return False
    text = str(args[0])
    return any(text in v for v in scan_result.values() if isinstance(v, str))


@builtin_func(
    "find_key",
    params={
        "scan_result": "识别结果字典",
        "*args": "目标文本",
    },
    returns="str",
)
def _find_key(scan_result: dict, *args) -> str:
    """在字典 values 中查找包含目标文本的项，返回其 key 名

    找不到时返回空字符串 ""，配合 if 判断。

    .wf 用法:
        scan [scene].[f1, f2, f3] as $scan
        eval $key = find_key($scan, "调律")
        if $key
            click [scene].$key
        end
    """
    if not isinstance(scan_result, dict) or not args:
        return ""
    target = str(args[0])
    for key, value in scan_result.items():
        if isinstance(value, str) and target in value:
            logger.debug(f"find_key: '{target}' 命中 {key}='{value}'")
            return key
    logger.debug(f"find_key: '{target}' 未找到")
    return ""


# ─── 列表/字典追加 ──────────────────────────────────────

@builtin_func(
    "append",
    params={
        "list_or_dict": "目标列表或字典",
        "*args": "列表追加元素；字典需依次传键和值",
    },
    returns="str",
)
def _append(list_or_dict, *args) -> str:
    """向列表追加元素，或向字典添加键值对

    - append($list, $value) → 追加 value 到 list
    - append($dict, $key, $value) → 设置 dict[key] = value

    返回空字符串（副作用操作）。

    .wf 用法:
        eval append($candidates, $equip_data)
        eval append($fingerprints, $slot, $fp)
    """
    if list_or_dict is None:
        return ""
    if isinstance(list_or_dict, list) and len(args) >= 1:
        list_or_dict.append(args[0])
    elif isinstance(list_or_dict, dict) and len(args) >= 2:
        list_or_dict[str(args[0])] = args[1]
    else:
        logger.warning(f"append: 参数不匹配 list={isinstance(list_or_dict, list)} args={len(args)}")
    return ""


@builtin_func(
    "random_choice",
    params={
        "items": "候选列表；空列表或非列表返回空串",
    },
    returns="any",
)
def _random_choice(_engine, items, *args):
    """从列表中随机取一个元素

    使用引擎注入的 ``rng``（模拟/回放时固定随机流），未注入时回退全局
    ``random``。空列表返回空串，不抛错。

    .wf 用法:
        eval $chosen = random_choice($tied)
    """
    if not isinstance(items, (list, tuple)) or not items:
        return ""
    rng = getattr(_engine, "_rng", None) or random
    return items[rng.randrange(len(items))]


# ─── 字典/列表扩展 ─────────────────────────────────────

@builtin_func(
    "len",
    params={
        "obj": "字典、列表或字符串",
    },
    returns="int",
)
def _len(obj) -> int:
    """返回长度

    - dict: 返回 key 数（含空值）
    - list: 返回元素数
    - str: 返回字符数
    - 其他: 返回 0

    .wf 用法:
        eval $n = len($dict)
        eval $n = len($list)
        if len($list) > 0
            ...
        end
    """
    if isinstance(obj, (dict, list, str)):
        return len(obj)
    return 0


@builtin_func(
    "keys",
    params={
        "obj": "目标字典",
        "*args": "其余参数忽略",
    },
    returns="list[str]",
)
def _keys(obj, *args) -> list:
    """返回字典所有 key 的列表

    非字典返回空列表。常用于 for 迭代：
        for k in keys($dict)
            ...
        end
    """
    if isinstance(obj, dict):
        return list(obj.keys())
    return []


@builtin_func(
    "values",
    params={
        "obj": "目标字典",
        "*args": "其余参数忽略",
    },
    returns="list",
)
def _values(obj, *args) -> list:
    """返回字典所有 value 的列表

    非字典返回空列表。
    """
    if isinstance(obj, dict):
        return list(obj.values())
    return []


@builtin_func(
    "has_key",
    params={
        "obj": "目标字典",
        "*args": "要检查的 key",
    },
    returns="bool",
)
def _has_key(obj, *args) -> bool:
    """检查字典是否包含指定 key

    .wf 用法:
        if has_key($dict, "target_key")
            ...
        end
    """
    if not isinstance(obj, dict) or not args:
        return False
    return str(args[0]) in obj


@builtin_func(
    "del_key",
    params={
        "obj": "目标字典",
        "*args": "要删除的 key",
    },
    returns="str",
)
def _del_key(obj, *args) -> str:
    """删除字典指定 key（不存在不报错）

    返回空字符串（副作用操作）。
    """
    if isinstance(obj, dict) and args:
        obj.pop(str(args[0]), None)
    return ""


@builtin_func(
    "remove",
    params={
        "obj": "目标列表",
        "*args": "要移除的值",
    },
    returns="str",
)
def _remove(obj, *args) -> str:
    """删除列表中首个匹配元素

    返回空字符串（副作用操作）。
    """
    if isinstance(obj, list) and args:
        try:
            obj.remove(args[0])
        except ValueError:
            pass
    return ""


@builtin_func(
    "slice",
    params={
        "obj": "目标列表",
        "*args": "起始下标与可选结束下标（闭区间）",
    },
    returns="list",
)
def _slice(obj, *args) -> list:
    """列表切片（闭区间）

    - slice($list, start, end) → list[start:end+1]
    - start/end 支持负数索引（Python 语义）
    - 越界自动截断，不报错
    - 非列表返回空列表
    """
    if not isinstance(obj, list) or len(args) < 2:
        return []
    try:
        start = int(args[0])
        end = int(args[1])
    except (TypeError, ValueError):
        return []
    return obj[start:end + 1]


# ─── 时间 ──────────────────────────────────────────────────

def _wall_time(_engine=None) -> float:
    """获取当前墙钟 Unix 时间戳；引擎注入了支持 wall_time() 的时钟时优先使用。"""
    import time

    clock = getattr(_engine, "runtime_clock", None)
    wall = getattr(clock, "wall_time", None)
    if callable(wall):
        return float(wall())
    return time.time()


@builtin_func(
    "clock",
    group="时间",
    returns="float",
)
def _clock(_engine=None) -> float:
    """获取当前 Unix 时间戳（秒精度 float）

    .wf 用法:
        eval $ts = clock()
        eval $elapsed = clock() - $start_ts
    """
    return _wall_time(_engine)


@builtin_func(
    "datetime",
    group="时间",
    params={
        "*args": "可选时间戳与格式串，省略时用当前时间",
    },
    returns="str",
)
def _datetime(_engine=None, *args) -> str:
    """时间格式化：支持当前时间或指定时间戳

    - datetime() → 当前时间，默认格式 "YYYY-MM-DD HH:MM:SS"
    - datetime("格式") → 当前时间，自定义 strftime 格式
    - datetime($ts) → 指定时间戳，默认格式
    - datetime($ts, "格式") → 指定时间戳，自定义格式

    .wf 用法:
        eval $start = clock()
        # ... 执行操作 ...
        eval $elapsed = clock() - $start
        log concat("开始时间: ", datetime($start, "%H:%M:%S"))
        log concat("当前时间: ", datetime())
    """
    from datetime import datetime
    default_fmt = "%Y-%m-%d %H:%M:%S"

    # 兼容直接按位置调用（非引擎注入）：首参为数值或格式串时归回 args
    if _engine is not None and isinstance(_engine, (int, float, str)):
        args = (_engine, *args)
        _engine = None

    if not args:
        # datetime() → 当前时间默认格式
        return datetime.fromtimestamp(_wall_time(_engine)).strftime(default_fmt)

    first = args[0]
    if isinstance(first, (int, float)):
        # 第一个参数是时间戳
        ts = float(first)
        fmt = str(args[1]) if len(args) > 1 else default_fmt
        return datetime.fromtimestamp(ts).strftime(fmt)
    else:
        # 第一个参数是格式字符串
        return datetime.fromtimestamp(_wall_time(_engine)).strftime(str(first))
