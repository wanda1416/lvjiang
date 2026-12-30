"""进程内唯一会话：所有调用方共享同一个 AccountSession。"""
from __future__ import annotations

import pytest

from lvjiang.core.account import service


@pytest.fixture(autouse=True)
def _clean_singleton():
    service.reset_session()
    yield
    service.reset_session()


def test_get_session_is_process_wide():
    session = service.get_session()
    assert session is service.get_session()

    service.reset_session()
    assert service.get_session() is not session


def test_android_account_bridge_shares_the_same_session():
    """手机端账户桥接不得自己 new 会话。"""
    from lvjiang.runtime.ondevice import account_api

    assert account_api._session() is service.get_session()
