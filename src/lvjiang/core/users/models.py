"""用户领域纯校验与文档常量（无 config / batch 依赖）。"""
from __future__ import annotations

import re

_VALID_USERNAME = re.compile(r"^[\w\u4e00-\u9fff-]{1,32}$")
USER_DOCUMENT_TYPE = "lvjiang.user"
USER_SCHEMA_VERSION = 2


def is_valid_username(name: str) -> bool:
    return bool(name) and bool(_VALID_USERNAME.fullmatch(name))
