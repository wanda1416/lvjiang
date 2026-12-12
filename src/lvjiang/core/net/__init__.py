"""公共网络传输原语：Happy Eyeballs (RFC 8305) 与同主机 Keep-Alive 连接复用。"""
from __future__ import annotations

from .http import (
    build_http_opener,
    clear_connection_pool,
    clear_family_preference,
    happy_eyeballs_connect,
    open_bytes,
    urlopen,
)

__all__ = [
    "build_http_opener",
    "clear_connection_pool",
    "clear_family_preference",
    "happy_eyeballs_connect",
    "open_bytes",
    "urlopen",
]
