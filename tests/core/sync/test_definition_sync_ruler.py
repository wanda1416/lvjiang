"""定义同步标尺：网络失败不覆盖，优先快进，双边分叉按版本号取基线合并，不建本地备份目录。"""
from __future__ import annotations

import base64
import gzip
import json

from lvjiang.core.sync.client import SyncConflict, SyncError


def _payload(text: str) -> str:
    return base64.b64encode(gzip.compress(text.encode("utf-8"))).decode("ascii")


def _bind_state(monkeypatch, module):
    box: dict = {}

    def load():
        return dict(box)

    def save(state):
        box.clear()
        box.update(state)

    monkeypatch.setattr(module, "profile_sync_state", load)
    monkeypatch.setattr(module, "save_profile_sync_state", save)
    return box


def test_offline_does_not_change_the_local_file(monkeypatch, tmp_path):
    from lvjiang.core.sync import definition_sync

    local = "quota:\n- key: keep\n"
    path = tmp_path / "defs" / "profile.yaml"
    path.parent.mkdir(parents=True)
    path.write_text(local, encoding="utf-8")
    _bind_state(monkeypatch, definition_sync)
    puts: list[dict] = []

    def post(route, data, token):
        raise SyncError("连不上账号服务", code="offline")

    monkeypatch.setattr(definition_sync, "post", post)
    report = definition_sync.sync_definition("t", path)

    assert puts == []
    assert report.pulled == 0
    assert path.read_text(encoding="utf-8") == local
    assert report.errors


def test_without_base_merges_both_sides_instead_of_deadlocking(monkeypatch, tmp_path):
    from lvjiang.core.sync import definition_sync

    local = "quota:\n- key: local_only\n"
    remote = "quota:\n- key: cloud_only\n"
    path = tmp_path / "defs" / "profile.yaml"
    path.parent.mkdir(parents=True)
    path.write_text(local, encoding="utf-8")
    _bind_state(monkeypatch, definition_sync)
    puts: list[dict] = []

    def post(route, data, token):
        if "payload_base64" in (data or {}):
            puts.append(data)
            return {"sha256": data["sha256"], "version": 3}
        return {
            "definition_sha256": "remote-sha",
            "definition_version": 2,
            "definition": {
                "payload_base64": _payload(remote),
                "zipped": True,
                "sha256": "remote-sha",
                "version": 2,
            },
        }

    monkeypatch.setattr(definition_sync, "post", post)
    report = definition_sync.sync_definition("t", path)

    assert report.errors == []
    assert report.pushed == 1
    assert len(puts) == 1
    text = path.read_text(encoding="utf-8")
    assert "local_only" in text and "cloud_only" in text


def test_clean_fast_forward_writes_remote_bytes_without_backup(monkeypatch, tmp_path):
    from lvjiang.core.sync import definition_sync

    local = "quota:\n- key: a\n  label: old\n"
    remote = "# keep\nquota:\n- key: a\n  label: new\n"
    path = tmp_path / "defs" / "profile.yaml"
    path.parent.mkdir(parents=True)
    path.write_bytes(local.encode("utf-8"))
    state = _bind_state(monkeypatch, definition_sync)
    state["definition_sha"] = definition_sync._sha(local.encode("utf-8"))
    state["definition_version"] = 1
    remote_sha = definition_sync._sha(remote.encode("utf-8"))
    puts: list[dict] = []

    def post(route, data, token):
        if "payload_base64" in (data or {}):
            puts.append(data)
            return {"sha256": "nope", "version": 3}
        return {
            "definition_sha256": remote_sha,
            "definition_version": 2,
            "definition": {
                "payload_base64": _payload(remote),
                "zipped": True,
                "sha256": remote_sha,
                "version": 2,
            },
        }

    monkeypatch.setattr(definition_sync, "post", post)
    report = definition_sync.sync_definition("t", path)

    assert puts == []
    assert report.pulled == 1
    assert path.read_bytes() == remote.encode("utf-8")
    assert state["definition_version"] == 2
    assert not list(path.parent.glob("_backup-*"))


def test_fast_forward_push_does_not_fetch_remote(monkeypatch, tmp_path):
    from lvjiang.core.sync import definition_sync

    local = "quota:\n- key: mine\n"
    path = tmp_path / "defs" / "profile.yaml"
    path.parent.mkdir(parents=True)
    path.write_text(local, encoding="utf-8")
    state = _bind_state(monkeypatch, definition_sync)
    state["definition_sha"] = "old-sha"
    state["definition_version"] = 2
    routes: list[str] = []
    puts: list[dict] = []

    def post(route, data, token):
        routes.append(route)
        if route == "/api/sync/state":
            return {"definition_sha256": "old-sha", "definition_version": 2}
        if "payload_base64" in (data or {}):
            puts.append(data)
            return {"sha256": data["sha256"], "version": 3}
        raise AssertionError("快进上传不应先 GET 云端正文")

    monkeypatch.setattr(definition_sync, "post", post)
    report = definition_sync.sync_definition("t", path)

    assert report.errors == []
    assert report.pushed == 1
    assert len(puts) == 1
    assert puts[0]["expected_version"] == 2
    assert state["definition_version"] == 3


def test_conflict_on_put_records_error_without_overwriting_local(monkeypatch, tmp_path):
    from lvjiang.core.sync import definition_sync

    local = "quota:\n- key: mine\n"
    path = tmp_path / "defs" / "profile.yaml"
    path.parent.mkdir(parents=True)
    path.write_text(local, encoding="utf-8")
    state = _bind_state(monkeypatch, definition_sync)
    state["definition_sha"] = "remote-sha"
    state["definition_version"] = 2

    def post(route, data, token):
        if route == "/api/sync/state":
            return {"definition_sha256": "remote-sha", "definition_version": 2}
        if "payload_base64" in (data or {}):
            raise SyncConflict({"error": "conflict", "definition": {"sha256": "other", "version": 3}})
        raise AssertionError("409 后不再当轮重拉")

    monkeypatch.setattr(definition_sync, "post", post)
    report = definition_sync.sync_definition("t", path)

    assert report.pushed == 0
    assert path.read_text(encoding="utf-8") == local
    assert any("下一轮同步" in error for error in report.errors)


def test_branch_diverged_changes_on_different_keys_are_merged_and_pushed(monkeypatch, tmp_path):
    """两边改不同 key：按版本号取基线、合并后上行，双方改动都保留，不问人。"""
    from lvjiang.core.sync import definition_sync

    base = "quota:\n- key: a\n  label: old\n- key: b\n  label: old2\n"
    local = "quota:\n- key: a\n  label: mine\n- key: b\n  label: old2\n"
    remote = "quota:\n- key: a\n  label: old\n- key: b\n  label: cloud\n"
    path = tmp_path / "defs" / "profile.yaml"
    path.parent.mkdir(parents=True)
    path.write_text(local, encoding="utf-8")
    state = _bind_state(monkeypatch, definition_sync)
    state["definition_sha"] = definition_sync._sha(base.encode("utf-8"))
    state["definition_version"] = 1
    asked: list[dict] = []
    puts: list[dict] = []

    def post(route, data, token):
        if data.get("version") == 1:
            asked.append(data)
            return {"definition": {
                "payload_base64": _payload(base),
                "zipped": True,
                "sha256": state["definition_sha"],
                "version": 1,
            }}
        if "payload_base64" in (data or {}):
            puts.append(data)
            return {"sha256": "pushed", "version": 3}
        return {
            "definition_sha256": definition_sync._sha(remote.encode("utf-8")),
            "definition_version": 2,
            "definition": {
                "payload_base64": _payload(remote),
                "zipped": True,
                "sha256": definition_sync._sha(remote.encode("utf-8")),
                "version": 2,
                "created_at": "2026-12-06T09:00:00Z",
            },
        }

    monkeypatch.setattr(definition_sync, "post", post)
    report = definition_sync.sync_definition("t", path)

    import yaml

    assert asked == [{"version": 1}]
    assert report.pushed == 1 and report.pulled == 0
    assert report.errors == []
    saved = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert [(item["key"], item["label"]) for item in saved["quota"]] == [
        ("a", "mine"), ("b", "cloud")]
    pushed = yaml.safe_load(
        gzip.decompress(base64.b64decode(puts[0]["payload_base64"])).decode("utf-8"))
    assert [(item["key"], item["label"]) for item in pushed["quota"]] == [
        ("a", "mine"), ("b", "cloud")]


def test_same_field_prefers_local_when_local_change_is_newer(monkeypatch, tmp_path):
    """同一字段两边都改：本机改动晚于云端那一版 → 本机赢并上行。"""
    from lvjiang.core.sync import definition_sync

    base = "quota:\n- key: a\n  label: old\n"
    local = "quota:\n- key: a\n  label: mine\n"
    remote = "quota:\n- key: a\n  label: cloud\n"
    path = tmp_path / "defs" / "profile.yaml"
    path.parent.mkdir(parents=True)
    path.write_text(local, encoding="utf-8")
    state = _bind_state(monkeypatch, definition_sync)
    state["definition_sha"] = definition_sync._sha(base.encode("utf-8"))
    state["definition_version"] = 1
    puts: list[dict] = []

    def post(route, data, token):
        if data.get("version") == 1:
            return {"definition": {
                "payload_base64": _payload(base), "zipped": True,
                "sha256": state["definition_sha"], "version": 1}}
        if "payload_base64" in (data or {}):
            puts.append(data)
            return {"sha256": "pushed", "version": 3}
        return {
            "definition_sha256": definition_sync._sha(remote.encode("utf-8")),
            "definition_version": 2,
            "definition": {
                "payload_base64": _payload(remote), "zipped": True,
                "sha256": definition_sync._sha(remote.encode("utf-8")),
                "version": 2, "created_at": "2020-01-01T00:00:00Z"}}

    monkeypatch.setattr(definition_sync, "post", post)
    report = definition_sync.sync_definition("t", path)

    assert report.pushed == 1
    # 采本机自身就证明上行前记过「本机改动时刻」——没有它云端会赢
    assert "mine" in path.read_text(encoding="utf-8")
    assert "definition_dirty_at" not in state          # 上行成功后清掉
    assert [name for name in state if name.startswith("definition_dirty")] == []


def test_same_field_prefers_cloud_when_local_change_time_is_unknown(monkeypatch, tmp_path):
    """同一字段两边都改、本机没记过改动时刻 → 采云端，只拉不推。"""
    from lvjiang.core.sync import definition_sync

    base = "quota:\n- key: a\n  label: old\n"
    local = "quota:\n- key: a\n  label: mine\n"
    remote = "quota:\n- key: a\n  label: cloud\n"
    path = tmp_path / "defs" / "profile.yaml"
    path.parent.mkdir(parents=True)
    path.write_text(local, encoding="utf-8")
    state = _bind_state(monkeypatch, definition_sync)
    state["definition_sha"] = definition_sync._sha(base.encode("utf-8"))
    state["definition_version"] = 1
    puts: list[dict] = []

    def post(route, data, token):
        if data.get("version") == 1:
            return {"definition": {
                "payload_base64": _payload(base), "zipped": True,
                "sha256": state["definition_sha"], "version": 1}}
        if "payload_base64" in (data or {}):
            puts.append(data)
            return {"sha256": "pushed", "version": 3}
        return {
            "definition_sha256": definition_sync._sha(remote.encode("utf-8")),
            "definition_version": 2,
            "definition": {
                "payload_base64": _payload(remote), "zipped": True,
                "sha256": definition_sync._sha(remote.encode("utf-8")),
                "version": 2, "created_at": "2026-12-06T09:00:00Z"}}

    monkeypatch.setattr(definition_sync, "post", post)
    # _mark_local_dirty 会写时刻，这里模拟"旧版本状态里没有这条记录"
    monkeypatch.setattr(definition_sync, "_mark_local_dirty", lambda sha: None)
    report = definition_sync.sync_definition("t", path)

    assert puts == []
    assert report.pulled == 1
    assert "cloud" in path.read_text(encoding="utf-8")


def test_merged_result_is_written_even_when_push_fails(monkeypatch, tmp_path):
    """合并结果先落盘再上行；上行失败时本机留着合并结果，下一轮继续。"""
    from lvjiang.core.sync import definition_sync

    base = "quota:\n- key: a\n  label: old\n- key: b\n  label: old2\n"
    local = "quota:\n- key: a\n  label: mine\n- key: b\n  label: old2\n"
    remote = "quota:\n- key: a\n  label: old\n- key: b\n  label: cloud\n"
    path = tmp_path / "defs" / "profile.yaml"
    path.parent.mkdir(parents=True)
    path.write_text(local, encoding="utf-8")
    state = _bind_state(monkeypatch, definition_sync)
    state["definition_sha"] = definition_sync._sha(base.encode("utf-8"))
    state["definition_version"] = 1

    def post(route, data, token):
        if data.get("version") == 1:
            return {"definition": {
                "payload_base64": _payload(base), "zipped": True,
                "sha256": state["definition_sha"], "version": 1}}
        if "payload_base64" in (data or {}):
            raise SyncError("网络超时", code="timeout")
        return {
            "definition_sha256": definition_sync._sha(remote.encode("utf-8")),
            "definition_version": 2,
            "definition": {
                "payload_base64": _payload(remote), "zipped": True,
                "sha256": definition_sync._sha(remote.encode("utf-8")),
                "version": 2, "created_at": "2026-12-06T09:00:00Z"}}

    monkeypatch.setattr(definition_sync, "post", post)
    report = definition_sync.sync_definition("t", path)

    import yaml

    assert report.pushed == 0
    assert any("网络超时" in error for error in report.errors)
    saved = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert [(item["key"], item["label"]) for item in saved["quota"]] == [
        ("a", "mine"), ("b", "cloud")]


def test_remote_delete_of_locally_edited_key_purges_references(monkeypatch, tmp_path):
    from lvjiang import constants
    from lvjiang.core.config.interface import interface_path
    from lvjiang.core.sync import definition_sync

    base = (
        "quota:\n"
        "- key: stay\n"
        "  sync_targets:\n"
        "  - key: quota:gone\n"
        "- key: gone\n"
        "  label: 旧\n"
    )
    local = (
        "quota:\n"
        "- key: stay\n"
        "  sync_targets:\n"
        "  - key: quota:gone\n"
        "- key: gone\n"
        "  label: 本机改过\n"
    )
    remote = (
        "quota:\n"
        "- key: stay\n"
        "  sync_targets:\n"
        "  - key: quota:gone\n"
    )
    path = tmp_path / "defs" / "profile.yaml"
    path.parent.mkdir(parents=True)
    path.write_bytes(local.encode("utf-8"))
    state = _bind_state(monkeypatch, definition_sync)
    state["definition_sha"] = definition_sync._sha(base.encode("utf-8"))
    state["definition_version"] = 1
    interface = interface_path()
    interface.parent.mkdir(parents=True, exist_ok=True)
    interface.write_text(json.dumps({
        "alert_history": {
            "alice:gone:orange:1": {"at": 1},
            "alice:stay:orange:1": {"at": 2},
        },
    }, ensure_ascii=False), encoding="utf-8")
    constants.BATCH_CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
    constants.BATCH_CONFIG_PATH.write_text(json.dumps({
        "groups": {"g": {"profile_sort_key": "gone", "name": "组"}},
    }, ensure_ascii=False), encoding="utf-8")

    def post(route, data, token):
        if data.get("version") == 1:
            return {"definition": {
                "payload_base64": _payload(base), "zipped": True,
                "sha256": state["definition_sha"], "version": 1,
            }}
        if "payload_base64" in (data or {}):
            return {"sha256": "pushed", "version": 3}
        return {
            "definition_sha256": "remote-sha",
            "definition_version": 2,
            "definition": {
                "payload_base64": _payload(remote),
                "zipped": True,
                "sha256": "remote-sha",
                "version": 2,
            },
        }

    monkeypatch.setattr(definition_sync, "post", post)
    report = definition_sync.sync_definition("t", path)

    assert report.pushed == 1
    import yaml
    saved = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert [item["key"] for item in saved["quota"]] == ["stay"]
    assert saved["quota"][0]["sync_targets"] == []
    alerts = json.loads(interface.read_text(encoding="utf-8"))["alert_history"]
    assert list(alerts) == ["alice:stay:orange:1"]
    batch = json.loads(constants.BATCH_CONFIG_PATH.read_text(encoding="utf-8"))
    assert "profile_sort_key" not in batch["groups"]["g"]


def test_restore_definition_version_writes_and_pushes_restored_from(monkeypatch, tmp_path):
    from lvjiang.core.sync import definition_sync

    path = tmp_path / "defs" / "profile.yaml"
    path.parent.mkdir(parents=True)
    path.write_text("quota:\n- key: cur\n", encoding="utf-8")
    state = _bind_state(monkeypatch, definition_sync)
    puts: list[dict] = []
    v1_text = "quota:\n- key: old_v1\n"

    def post(route, data, token):
        if data.get("version") == 1:
            return {"definition": {
                "version": 1, "sha256": "sha-v1",
                "payload_base64": _payload(v1_text), "zipped": True,
            }}
        if "payload_base64" in (data or {}):
            puts.append(data)
            return {"sha256": data["sha256"], "version": 3, "updated_at": "2026-12-04T09:00:00"}
        return {"definition": {
            "version": 2, "sha256": "sha-v2",
            "payload_base64": _payload("quota:\n- key: cur\n"), "zipped": True,
        }}

    monkeypatch.setattr(definition_sync, "post", post)
    restored = definition_sync.restore_definition_version("t", 1, path)

    assert restored.version == 3
    assert restored.restored_from == 1
    assert puts[0]["expected_version"] == 2
    assert puts[0]["restored_from"] == 1
    assert path.read_text(encoding="utf-8") == v1_text
    assert state["definition_version"] == 3


def test_mirror_pull_to_local_purges_deleted_key_references(monkeypatch, tmp_path):
    from lvjiang import constants
    from lvjiang.core.config.interface import interface_path
    from lvjiang.core.sync import definition_sync

    local = "quota:\n- key: stay\n- key: gone\n"
    remote = "quota:\n- key: stay\n"
    path = tmp_path / "defs" / "profile.yaml"
    path.parent.mkdir(parents=True)
    path.write_text(local, encoding="utf-8")
    _bind_state(monkeypatch, definition_sync)

    interface = interface_path()
    interface.parent.mkdir(parents=True, exist_ok=True)
    interface.write_text(json.dumps({
        "alert_history": {
            "alice:gone:orange:1": {"at": 1},
            "alice:stay:orange:1": {"at": 2},
        },
    }, ensure_ascii=False), encoding="utf-8")
    constants.BATCH_CONFIG_PATH.parent.mkdir(parents=True, exist_ok=True)
    constants.BATCH_CONFIG_PATH.write_text(json.dumps({
        "groups": {"g": {"profile_sort_key": "gone", "name": "组"}},
    }, ensure_ascii=False), encoding="utf-8")

    def post(route, data, token):
        return {
            "definition_sha256": "remote-sha",
            "definition_version": 2,
            "definition": {
                "payload_base64": _payload(remote),
                "zipped": True,
                "sha256": "remote-sha",
                "version": 2,
            },
        }

    monkeypatch.setattr(definition_sync, "post", post)
    report = definition_sync.sync_definition("t", path, allow_push=False)

    assert report.errors == []
    assert report.pulled == 1
    alerts = json.loads(interface.read_text(encoding="utf-8"))["alert_history"]
    assert list(alerts) == ["alice:stay:orange:1"]
    batch = json.loads(constants.BATCH_CONFIG_PATH.read_text(encoding="utf-8"))
    assert "profile_sort_key" not in batch["groups"]["g"]


def test_clear_local_sync_state_drops_watermarks():
    """清水位只清三条通道的记录，不碰登录态与本地数据。"""
    from lvjiang.core.account.service import load_profile, mutate_profile
    from lvjiang.core.sync.initial import clear_local_sync_state

    def _seed(profile: dict) -> None:
        profile["users_sync"] = {"alice": 1}
        profile["profile_sync"] = {"definition_sha": "x", "definition_version": 3}
        profile["document_sync"] = {"doc": {"revision": 1}}

    mutate_profile(_seed)

    clear_local_sync_state()

    profile = load_profile()
    assert "users_sync" not in profile
    assert "profile_sync" not in profile
    assert "document_sync" not in profile
