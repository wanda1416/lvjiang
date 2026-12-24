"""yysls 会话节点目录约定回归测试。"""
from __future__ import annotations

from pathlib import Path


def test_yysls_session_node_uses_plugin_data_dir(tmp_path: Path, monkeypatch) -> None:
    from lvjiang import constants
    from lvjiang.apps.yysls.core.config import session_node

    monkeypatch.setattr(constants, "SESSION_CONFIG_DIR", tmp_path / "session")
    session_node.reset_session_storage()
    try:
        store = session_node.get_store()
        assert store.root == tmp_path / "session" / "yysls"
    finally:
        session_node.reset_session_storage()
