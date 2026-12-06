"""ProfileDB Mixin 的宿主类型契约（仅用于静态检查，运行期退化为 object）。"""

from __future__ import annotations

import sqlite3
from typing import TYPE_CHECKING, Protocol

if TYPE_CHECKING:
    class _ProfileDBHost(Protocol):
        def _borrow_connection(self) -> sqlite3.Connection: ...
        def _release_connection(self, conn: sqlite3.Connection) -> None: ...
        def _begin(self, conn: sqlite3.Connection) -> None: ...
        def _commit(self, conn: sqlite3.Connection) -> None: ...
        def _rollback(self, conn: sqlite3.Connection) -> None: ...

    _ProfileDBMixinBase = _ProfileDBHost
else:
    _ProfileDBMixinBase = object
