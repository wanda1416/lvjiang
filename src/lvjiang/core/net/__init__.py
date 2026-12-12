"""公共网络传输原语：httpx 统一协议层 + Happy Eyeballs (RFC 8305) 建连。"""
from __future__ import annotations

from .http import (
    clear_connection_pool,
    clear_family_preference,
    happy_eyeballs_connect,
    open_bytes,
    urlopen,
)

__all__ = [
    "clear_connection_pool",
    "clear_family_preference",
    "happy_eyeballs_connect",
    "open_bytes",
    "urlopen",
]
