"""历史聚合不可跨用户串数，也不能用消耗抵扣累计获取量；按周期聚合只取本周期。"""
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from types import SimpleNamespace

import pytest
import yaml

from lvjiang.core.profile.periods import current_period_window
from lvjiang.core.profile.repository import ProfileDB, get_profile_db
from lvjiang.core.profile.transactions import profile_transaction
from lvjiang.workflows.builtins.profile import _profile_history_aggregate


@pytest.fixture
def weekly_quota_profile():
    """写一个按周（周五 05:00）重置的 quota key，供周期窗口用例使用。"""
    import lvjiang.core.profile.schema as profile_config

    profile_config._PROFILE_PATH.parent.mkdir(parents=True, exist_ok=True)
    profile_config._PROFILE_PATH.write_text(
        yaml.safe_dump(
            {
                "quota": [{
                    "key": "weekly_task", "label": "周任务", "period": "week",
                    "reset_time": "05:00", "reset_day": 5,
                }],
                "stock": [{"key": "item", "label": "道具"}],
            },
            allow_unicode=True,
        ),
        encoding="utf-8",
    )
    profile_config._config = None
    yield
    profile_config._config = None


def test_aggregate_filters_user_source_type_and_direction():
    db = get_profile_db()
    # 有一条未声明 delta 的历史，聚合应使用已保存的新旧值而不是漏掉。
    db.upsert('tester', 'stock', 'item', 2, op_type='set', source='supply')
    db.upsert('tester', 'stock', 'item', 1, op_type='delta', delta_value=-1, source='supply')
    db.upsert('tester', 'stock', 'item', 4, op_type='set', delta_value=3, source='supply')
    db.upsert('tester', 'stock', 'item', 5, op_type='delta', delta_value=1, source='other')
    db.upsert('other-user', 'stock', 'item', 99, op_type='delta', delta_value=99, source='supply')
    env = SimpleNamespace(run_username='tester')
    assert _profile_history_aggregate(env, 'stock:item', 'sum', 'supply', ['set', 'delta'], 'pos') == 5
    assert _profile_history_aggregate(env, 'stock:item', 'sum', 'supply', ['delta'], 'all') == -1
    assert _profile_history_aggregate(env, 'stock:item', 'count', 'supply', ['delta'], 'neg') == 1
    assert _profile_history_aggregate(env, 'stock:item', 'max', 'supply', None, 'pos') == 3
    assert _profile_history_aggregate(env, 'stock:item', 'min', 'supply', None, 'pos') == 2
    assert _profile_history_aggregate(env, 'stock:item', 'avg', 'supply', None, 'pos') == 2.5
    assert _profile_history_aggregate(env, 'stock:item', 'sum', 'missing') == 0
    with pytest.raises(ValueError):
        _profile_history_aggregate(env, 'stock:item', 'unsafe SQL')


def test_aggregate_sees_transaction_writes_but_rollback_discards_history():
    db = get_profile_db()
    with pytest.raises(RuntimeError, match='rollback'):
        with profile_transaction(db):
            db.upsert('tester', 'stock', 'item', 2, op_type='delta', delta_value=2, source='supply')
            assert db.get_entry('tester', 'stock', 'item').value == 2
            assert db.aggregate_history('tester', 'stock', 'item', source='supply') == 2
            raise RuntimeError('rollback')
    assert db.aggregate_history('tester', 'stock', 'item', source='supply') == 0
    assert not db.get_entry('tester', 'stock', 'item')


def test_independent_connections_cannot_both_read_and_spend_remaining_limit(tmp_path):
    first = ProfileDB(tmp_path / 'shared.db')
    second = ProfileDB(tmp_path / 'shared.db')
    staged, release, attempting = threading.Event(), threading.Event(), threading.Event()
    def receive_first():
        with profile_transaction(first):
            first.upsert('tester', 'stock', 'item', 1, op_type='delta', delta_value=1, source='supply')
            staged.set()
            assert release.wait(3)
    def receive_second():
        attempting.set()
        with profile_transaction(second):
            received = second.aggregate_history('tester', 'stock', 'item', source='supply', direction='pos')
            if received >= 1:
                return False
            second.upsert('tester', 'stock', 'item', 1, op_type='delta', delta_value=1, source='supply')
            return True
    with ThreadPoolExecutor(max_workers=2) as pool:
        one = pool.submit(receive_first)
        try:
            assert staged.wait(3)
            two = pool.submit(receive_second)
            assert attempting.wait(3)
        finally:
            release.set()
        one.result(timeout=3)
        assert two.result(timeout=3) is False
    assert second.aggregate_history('tester', 'stock', 'item', source='supply', direction='pos') == 1


def test_aggregate_period_window_uses_key_declared_boundary(weekly_quota_profile):
    """本周期只算周期内的行；窗口起点上上一周期收尾的 reset 行默认不计。"""
    db = get_profile_db()
    env = SimpleNamespace(run_username='tester')
    boundary, _ = current_period_window('week', '05:00', 5)
    start = boundary.isoformat(timespec='seconds')
    earlier = (boundary - timedelta(minutes=1)).isoformat(timespec='seconds')
    later = (boundary + timedelta(hours=2)).isoformat(timespec='seconds')

    # 账本行的 event_at 由 history_ts 决定（event_at 只写条目）
    db.upsert('tester', 'quota', 'weekly_task', 8, event_at=earlier,
              history_ts=earlier, op_type='set', delta_value=8, source='任务')
    db.upsert('tester', 'quota', 'weekly_task', 12, event_at=earlier,
              history_ts=earlier, op_type='set', delta_value=4, source='任务')
    # 跨周期写入前固化的归零行：值 0，event_at 恰为周期边界
    db.upsert('tester', 'quota', 'weekly_task', 0, event_at=start,
              history_ts=start, op_type='reset', delta_value=-12)
    db.upsert('tester', 'quota', 'weekly_task', 3, event_at=later,
              history_ts=later, op_type='set', delta_value=3, source='任务')

    assert _profile_history_aggregate(env, 'weekly_task', 'sum', None, None, 'all', 'current') == 3
    assert _profile_history_aggregate(env, 'weekly_task', 'count', None, None, 'all', 'current') == 1
    # 显式指定类型时口径完全由调用方决定（此时 reset 会被算进来）
    assert _profile_history_aggregate(env, 'weekly_task', 'sum', None, ['set', 'reset'], 'all',
                                      'current') == -9
    # 省略 period 仍是全部历史：正向取得量 8 + 4 + 3
    assert _profile_history_aggregate(env, 'weekly_task', 'sum', None, ['set', 'delta'], 'pos') == 15
    assert _profile_history_aggregate(env, 'weekly_task', 'sum', None, ['set', 'delta'], 'pos',
                                      'current') == 3


def test_aggregate_explicit_period_name_keeps_definition_reset_time(weekly_quota_profile):
    """显式写周期名时仍用定义里的 reset_time（05:00），而不是自然日 00:00。"""
    db = get_profile_db()
    env = SimpleNamespace(run_username='tester')
    day_start, _ = current_period_window('day', '05:00', 5)
    before = (day_start - timedelta(minutes=30)).isoformat(timespec='seconds')  # 04:30
    after = (day_start + timedelta(minutes=30)).isoformat(timespec='seconds')   # 05:30
    db.upsert('tester', 'quota', 'weekly_task', 100, event_at=before,
              history_ts=before, op_type='set', delta_value=100, source='任务')
    db.upsert('tester', 'quota', 'weekly_task', 106, event_at=after,
              history_ts=after, op_type='set', delta_value=6, source='任务')

    assert _profile_history_aggregate(env, 'weekly_task', 'sum', None, ['set'], 'all', 'day') == 6


def test_aggregate_period_rejects_keys_and_names_without_period(weekly_quota_profile):
    env = SimpleNamespace(run_username='tester')
    with pytest.raises(ValueError, match='没有声明周期'):
        _profile_history_aggregate(env, 'stock:item', 'sum', None, None, 'all', 'current')
    with pytest.raises(ValueError, match='未注册'):
        _profile_history_aggregate(env, 'weekly_task', 'sum', None, None, 'all', 'nope')


def test_aggregate_period_boundary_failure_is_explicit(weekly_quota_profile, monkeypatch):
    """周期边界解不出来时报出周期名，不静默退化成「全部历史」口径。"""
    from lvjiang.core.profile import periods as period_registry

    def broken(_reset_time, _now, _reset_day):
        raise ValueError("当前时间不在任何赛季范围内")

    monkeypatch.setitem(period_registry._PERIODS, 'broken_period',
                        period_registry.ProfilePeriod('broken_period', '坏周期', broken))
    env = SimpleNamespace(run_username='tester')
    with pytest.raises(ValueError, match="无法解析周期 broken_period"):
        _profile_history_aggregate(env, 'weekly_task', 'sum', None, None, 'all', 'broken_period')
