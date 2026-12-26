"""验证旧版 ``config/session/tuning_history.db`` 到 ``yysls/tuning_history.db`` 的自动迁移。"""
from __future__ import annotations

from pathlib import Path

from lvjiang.apps.yysls_tuning.core.tuning_history.models import TuningRunSummary
from lvjiang.apps.yysls_tuning.core.tuning_history.repository import (
    TuningHistoryRepository,
    default_db_path,
    migrate_legacy_tuning_history_db,
)


def _seed_run(db_path: Path, run_id: str) -> None:
    repo = TuningHistoryRepository(db_path)
    repo.create_run(
        TuningRunSummary(
            run_id=run_id,
            started_at="2026-01-01T00:00:00+00:00",
            finished_at="2026-01-01T00:01:00+00:00",
            username="测试角色",
            status="completed",
            stop_reason="完成",
        )
    )


def test_migrate_legacy_tuning_history_db_moves_main_and_sidecars(tmp_path: Path) -> None:
    session_dir = tmp_path / "config" / "session"
    legacy = session_dir / "tuning_history.db"
    _seed_run(legacy, "legacy-run-1")
    # 模拟 WAL/SHM 伴随文件存在
    wal = session_dir / "tuning_history.db-wal"
    shm = session_dir / "tuning_history.db-shm"
    wal.write_bytes(b"")
    shm.write_bytes(b"")

    target = migrate_legacy_tuning_history_db(session_dir)

    assert target == session_dir / "yysls" / "tuning_history.db"
    assert target.is_file()
    assert not legacy.exists()
    assert not wal.exists()
    assert not shm.exists()
    assert (session_dir / "yysls" / "tuning_history.db-wal").is_file()
    assert (session_dir / "yysls" / "tuning_history.db-shm").is_file()

    migrated = TuningHistoryRepository(target)
    runs = migrated.list_runs()
    assert [r.run_id for r in runs] == ["legacy-run-1"]


def test_migrate_legacy_tuning_history_db_is_idempotent_and_preserves_target(tmp_path: Path) -> None:
    session_dir = tmp_path / "config" / "session"
    legacy = session_dir / "tuning_history.db"
    target = session_dir / "yysls" / "tuning_history.db"
    _seed_run(legacy, "legacy-run")
    _seed_run(target, "new-run")

    result = migrate_legacy_tuning_history_db(session_dir)

    assert result == target
    assert legacy.is_file()
    runs = TuningHistoryRepository(target).list_runs()
    assert [r.run_id for r in runs] == ["new-run"]


def test_migrate_legacy_tuning_history_db_noop_when_missing(tmp_path: Path) -> None:
    session_dir = tmp_path / "config" / "session"
    target = migrate_legacy_tuning_history_db(session_dir)
    assert target == session_dir / "yysls" / "tuning_history.db"
    assert not target.parent.exists()


def test_default_db_path_uses_yysls_subdir_and_auto_migrates() -> None:
    from lvjiang.core.paths import session_directory

    session_dir = session_directory()
    legacy = session_dir / "tuning_history.db"
    _seed_run(legacy, "auto-migrated")

    resolved = default_db_path()

    assert resolved == session_dir / "yysls" / "tuning_history.db"
    assert resolved.is_file()
    assert not legacy.exists()
    assert [r.run_id for r in TuningHistoryRepository(resolved).list_runs()] == ["auto-migrated"]
