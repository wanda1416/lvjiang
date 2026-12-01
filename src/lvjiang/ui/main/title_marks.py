"""主窗口标题上的提权标记。

标题有两个来源：默认的 ``律匠 - 通用视觉 RPA 引擎 vX.Y.Z``，或插件注册的
``window_title``（如燕云调律工具）。标记不重新推导标题本身，只把已存在的标记
剥掉再按当前进程是否提权追加——因此对**任意标题**生效，重复调用也不会叠加，
无需在窗口上另存一份「基名」状态。

提权是进程属性（Windows 上由令牌决定，运行期不会变），所以启动时标一次即可。
这里只做纯字符串计算，读写窗口由调用方负责，便于在无 Qt 的用例里验证。
"""

from __future__ import annotations

#: 提权标记。全角括号与正文之间不留空格，避免被当成标题里的另一个词。
ELEVATED_SUFFIX = "（管理员）"


def mark_title(current: str, elevated: bool) -> str:
    """返回带/不带提权标记的标题。

    Args:
        current: 窗口当前标题（可能已带标记，也可能被插件或只读提示改过）。
        elevated: 当前进程是否以管理员权限启动。

    Returns:
        提权时在末尾追加标记；否则去掉已有标记后原样返回。
    """
    base = current.replace(ELEVATED_SUFFIX, "")
    return base + ELEVATED_SUFFIX if elevated else base
