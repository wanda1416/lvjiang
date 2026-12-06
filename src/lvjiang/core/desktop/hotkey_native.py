"""Windows 系统级热键（``RegisterHotKey``）的纯粹解析与常量定义（无 PyQt6 依赖）。"""
from __future__ import annotations

WM_HOTKEY = 0x0312
MOD_ALT = 0x0001
MOD_CONTROL = 0x0002
MOD_SHIFT = 0x0004
# 按住不放时系统不重复投递：Alt+F8 这类恢复键位重复触发只会把窗口反复
# 最小化/唤回，看起来像“没反应”。
MOD_NOREPEAT = 0x4000

_MODIFIERS = {
    "alt": MOD_ALT,
    "ctrl": MOD_CONTROL,
    "control": MOD_CONTROL,
    "shift": MOD_SHIFT,
}

# 只接受 F8~F12，与 HotkeyConfig 的键位范围保持一致（VK_F8=0x77 … VK_F12=0x7B）。
# F1~F4 归菜单、F5~F7 归插件，这两段留给窗口内快捷键：系统热键会先于窗口拿到
# 裸键，占用了菜单就永远收不到。
_VK_KEYS = {f"F{i}": 0x6F + i for i in range(8, 13)}

_HOTKEY_ID_BASE = 0xA170


def parse_hotkey(text: str) -> tuple[int, int] | None:
    """把 ``Alt+F8`` 解析成 ``(modifiers, vk)``；不支持的写法返回 ``None``。"""
    parts = [p for p in str(text or "").replace(" ", "").split("+") if p]
    if not parts:
        return None
    *raw_mods, key = parts
    vk = _VK_KEYS.get(key.upper())
    if vk is None:
        return None
    mods = 0
    for raw in raw_mods:
        bit = _MODIFIERS.get(raw.lower())
        if bit is None:
            return None
        mods |= bit
    return mods, vk
