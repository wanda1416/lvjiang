"""袅袅之音领域文档声明——经 ``AppHooks.sync_document_modules`` import 时注册。

- ``linger``：用户级，``users/<用户名>.linger.json``，袅袅之音清单的已得记录。
  kind 名不带 ``ing``，云端按 ``(账号, 用户名, linger)`` 存，一旦有数据不可改名。
"""
from __future__ import annotations

from .....core.sync.registry import register_user_document_kind
from ...core.linger.store import DOCUMENT_KIND as LINGER_KIND
from ...core.linger.store import DOCUMENT_SUFFIX as LINGER_SUFFIX

register_user_document_kind(LINGER_KIND, LINGER_SUFFIX)
