"""保护在线修正不污染用户配置、坏包不破坏可用预置的持续契约。"""
import io
import json
import sys
import zipfile
from pathlib import Path

import pytest

from lvjiang.core.config.update_store import UpdateStore
from lvjiang.core.updates.bundle import (
    digest,
    json_bytes,
    make_manifest,
    pack,
    series,
    tree_digest,
    unpack,
)


def write_files(root, files):
    for name, data in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)


def test_cumulative_unknown_files_and_local_survive(tmp_path):
    base = {"app.yaml": b"delay: 1", "workflows/test.wf": b"old"}
    write_files(tmp_path / "system", base)
    write_files(tmp_path / "local", {"app.yaml": b"delay: 9"})
    store = UpdateStore(tmp_path, "0.15.0.2")
    update = {"app.yaml": b"delay: 2", "new/.future": b"\xff\x00"}
    manifest, archive = make_manifest("0.15.0", 5, base, update)
    seen = []
    store.install(manifest, archive,
                  activate=lambda path, changed: seen.append((path / "app.yaml").read_bytes()))
    assert seen == [b"delay: 2"]
    assert (tmp_path / "system/new/.future").read_bytes() == b"\xff\x00"
    assert (tmp_path / "local/app.yaml").read_bytes() == b"delay: 9"
    assert unpack((tmp_path / "updates/v0.15.0/r0.zip").read_bytes()) == base
    assert (tmp_path / f"updates/v0.15.0/public/r5/{digest(json_bytes(manifest))}/update.zip").read_bytes() == archive
    # 下一修订撤回全部覆盖，无需反向补丁链。
    manifest, archive = make_manifest("0.15.0", 6, base, {})
    store.install(manifest, archive, activate=lambda *args: None)
    assert (tmp_path / "system/app.yaml").read_bytes() == base["app.yaml"]
    assert not (tmp_path / "system/new/.future").exists()


def test_activation_failure_does_not_revert_committed_installation(tmp_path):
    base = {"app.yaml": b"old"}
    write_files(tmp_path / "system", base)
    store = UpdateStore(tmp_path, "0.15.0")
    manifest, archive = make_manifest("0.15.0", 1, base, {"app.yaml": b"new"})
    activated = []

    def activate(path, changed):
        activated.append((path / "app.yaml").read_bytes())
        if activated[-1] == b"new":
            raise RuntimeError("模拟内存切换失败")

    store.install(manifest, archive, activate=activate)
    assert activated == [b"new"]
    assert (tmp_path / "system/app.yaml").read_bytes() == b"new"
    assert store._state()["revision"] == 1
    assert not (tmp_path / "updates/transaction.json").exists()


def test_same_revision_is_untouched_and_archive_is_content_addressed(tmp_path):
    """修订号相同就不动；归档目录以完整清单摘要命名。"""
    base = {"app.yaml": b"old"}
    write_files(tmp_path / "system", base)
    store = UpdateStore(tmp_path, "0.15.0")
    first, first_archive = make_manifest("0.15.0", 1, base, {"app.yaml": b"new"})
    store.install(first, first_archive, activate=lambda *args: None)
    archive_path = store.root / "public/r1" / digest(json_bytes(first)) / "update.zip"
    assert archive_path.read_bytes() == first_archive
    # 同修订的不同内容不重装，也不写第二份归档。
    second, second_archive = make_manifest("0.15.0", 1, base, {"app.yaml": b"other"})
    assert store.install(second, second_archive, activate=lambda *args: None) == ()
    assert (tmp_path / "system/app.yaml").read_bytes() == b"new"
    assert not (store.root / "public/r1" / digest(json_bytes(second))).exists()
    store.prune_archives()
    assert archive_path.is_file()
    member_manifest = json_bytes({"key_id": "example"})
    encrypted = b"encrypted package"
    metadata = {"package_version": 3}
    store.cache_member(metadata, member_manifest, encrypted)
    member_dir = store.root / "member/r3" / digest(member_manifest)
    assert member_dir.joinpath("manifest.json").read_bytes() == member_manifest
    assert member_dir.joinpath("package.bin").read_bytes() == encrypted


def test_published_baseline_mismatch_does_not_block_install(tmp_path):
    """发布方基于另一份预置打的包，仍可叠加到客户端当前 system。"""
    client = {"app.yaml": b"client", "workflows/local.wf": b"wait 0.1\n"}
    write_files(tmp_path / "system", client)
    store = UpdateStore(tmp_path, "0.15.0")
    published, archive = make_manifest("0.15.0", 3, {"app.yaml": b"published"},
                                       {"workflows/added.wf": b"wait 0.2\n"})
    assert published["baseline_sha256"] != tree_digest(client)
    store.install(published, archive, activate=lambda *args: None)
    assert (tmp_path / "system/workflows/added.wf").read_bytes() == b"wait 0.2\n"
    # 补丁未提及的文件保持客户端版本，不要求两端预置一致。
    assert (tmp_path / "system/app.yaml").read_bytes() == b"client"
    assert (tmp_path / "system/workflows/local.wf").read_bytes() == b"wait 0.1\n"


def test_wrong_series_is_rejected(tmp_path):
    base = {"app.yaml": b"official"}
    write_files(tmp_path / "system", base)
    store = UpdateStore(tmp_path, "0.15.0")
    manifest, archive = make_manifest("0.15.1", 1, base, {})
    with pytest.raises(ValueError, match="系列"):
        store.install(manifest, archive, activate=lambda *args: None)
    assert series("0.15.0.3") == "0.15.0"
    assert series("0.15.0rc1") == "0.15.0"


def test_archive_rejects_escape_and_case_collisions():
    stream = io.BytesIO()
    with zipfile.ZipFile(stream, "w") as archive:
        archive.writestr("../local/app.yaml", "bad")
    with pytest.raises(ValueError, match="路径"):
        unpack(stream.getvalue())
    with pytest.raises(ValueError, match="冲突"):
        pack({"a": b"1", "A/b": b"2"})


def test_recovery_rolls_back_interrupted_swap(tmp_path):
    base = {"app.yaml": b"old"}
    token = "a" * 32
    write_files(tmp_path / "system", {"app.yaml": b"new"})
    write_files(tmp_path / f"updates/previous-{token}", base)
    journal = {"token": token, "app_series": "0.15.0", "previous_state": {"revision": 1}}
    (tmp_path / "updates/transaction.json").write_text(json.dumps(journal), encoding="utf-8")
    store = UpdateStore(tmp_path, "0.15.0")
    store.recover()
    assert (tmp_path / "system/app.yaml").read_bytes() == b"old"
    assert json.loads((tmp_path / "updates/v0.15.0/state.json").read_text(encoding="utf-8"))["revision"] == 1


def test_prerelease_baseline_and_recovery_do_not_touch_final_archives(tmp_path):
    beta = {"app.yaml": b"beta"}
    final = {"app.yaml": b"final"}
    write_files(tmp_path / "system", beta)
    beta_store = UpdateStore(tmp_path, "0.15.0b1")
    beta_store._baseline()
    write_files(tmp_path / "system", final)
    final_store = UpdateStore(tmp_path, "0.15.0")
    final_store._baseline()
    assert unpack((beta_store.root / "r0.zip").read_bytes()) == beta
    assert unpack((final_store.root / "r0.zip").read_bytes()) == final
    token = "b" * 32
    write_files(tmp_path / f"updates/previous-{token}", beta)
    journal = {"token": token, "app_series": "0.15.0", "app_version": "0.15.0b1",
               "previous_state": {"revision": 1}}
    (tmp_path / "updates/transaction.json").write_bytes(json_bytes(journal))
    final_store.recover()
    assert json.loads(beta_store.state_path.read_bytes())["revision"] == 1
    assert not final_store.state_path.exists()


def test_member_install_and_withdrawal_ignore_public_revision_dependency(tmp_path, monkeypatch):
    """会员包按授权安装与撤回，不因发布方修订序号拒绝。"""
    monkeypatch.setattr("lvjiang.core.updates.release.get_version", lambda: "0.15.0")
    base = {"base.bin": b"base"}
    write_files(tmp_path / "system", base)
    store = UpdateStore(tmp_path, "0.15.0")
    member = {"member.bin": b"member"}
    metadata = {"config_version": 4, "public_revisions": {"0.15.0": 2}}
    store.install(member_files=member, member_metadata=metadata,
                  activate=lambda *a: None)
    assert (tmp_path / "system/member.bin").read_bytes() == b"member"
    manifest, archive = make_manifest("0.15.0", 2, base, {})
    store.install(manifest, archive, member_files=member, member_metadata=metadata,
                  activate=lambda *a: None)
    store.install(member_files={}, member_metadata={"config_version": 3},
                  activate=lambda *a: None)
    assert not (tmp_path / "system/member.bin").exists()
    store.install(member_files=member, member_metadata={**metadata, "config_version": 3},
                  activate=lambda *a: None)
    assert (tmp_path / "system/member.bin").read_bytes() == b"member"
    assert store._state()["revision"] == 2


def test_rollback_republish_and_manifest_deletion_rebuild_from_r0(tmp_path):
    base = {"base.bin": b"base", "old.bin": b"old"}
    write_files(tmp_path / "system", base)
    write_files(tmp_path / "local", {"old.bin": b"local"})
    store = UpdateStore(tmp_path, "0.15.0")
    def install(revision, files, deleted=()):
        manifest, archive = make_manifest("0.15.0", revision, base, files, delete_files=deleted)
        store.install(manifest, archive, activate=lambda *a: None)
        return manifest
    install(1, {"base.bin": b"first"})
    old = install(2, {"base.bin": b"second"}, ("old.bin",))
    assert not (tmp_path / "system/old.bin").exists()
    assert (tmp_path / "local/old.bin").read_bytes() == b"local"
    install(1, {"base.bin": b"first"})
    assert (tmp_path / "system/old.bin").read_bytes() == b"old"
    new = install(2, {"base.bin": b"replacement"})
    assert digest(json_bytes(old)) != digest(json_bytes(new))
    assert len(list((store.root / "public/r2").iterdir())) == 2
    store.install(reset_public=True, activate=lambda *a: None)
    assert (tmp_path / "system/base.bin").read_bytes() == b"base"
    assert store._state()["revision"] == 0
    store.prune_archives()
    assert (store.root / "r0.zip").exists()
    # 撤回后只保留可回滚的上一选择，更早的同修订归档被回收。
    assert (store.root / f"public/r2/{digest(json_bytes(new))}").is_dir()
    assert not (store.root / f"public/r2/{digest(json_bytes(old))}").exists()


def test_manifest_rejects_unsafe_deletion_path():
    base = {"base.bin": b"base"}
    with pytest.raises(ValueError):
        make_manifest("0.15.0", 1, base, base, delete_files=("../local/file",))


def test_member_withdrawal_resets_member_revision(tmp_path):
    """撤回会员必须同时把会员修订归零，否则之后会被当成「远端未变」永不拉取。"""
    base = {"base.bin": b"base"}
    write_files(tmp_path / "system", base)
    store = UpdateStore(tmp_path, "0.15.0")
    store.install(member_files={"member.bin": b"member"},
                  member_metadata={"config_version": 3}, activate=lambda *a: None)
    assert store._state()["member_index_revision"] == 3
    store.install(member_files={}, member_metadata={}, activate=lambda *a: None)
    assert store._state()["member_index_revision"] == 0
    assert not (tmp_path / "system/member.bin").exists()


def test_member_update_replays_recorded_public_revision(tmp_path):
    """公开修订未变、只有会员变化时，重放上一版公开层再叠加会员。"""
    base = {"base.bin": b"base"}
    write_files(tmp_path / "system", base)
    store = UpdateStore(tmp_path, "0.15.0")
    manifest, archive = make_manifest("0.15.0", 3, base, {"base.bin": b"public3"})
    store.install(manifest, archive, activate=lambda *a: None)
    store.install(member_files={"member.bin": b"m1"},
                  member_metadata={"config_version": 1}, activate=lambda *a: None)
    store.install(member_files={"member.bin": b"m2"},
                  member_metadata={"config_version": 2}, activate=lambda *a: None)
    assert (tmp_path / "system/base.bin").read_bytes() == b"public3"
    assert (tmp_path / "system/member.bin").read_bytes() == b"m2"
    assert store._state()["revision"] == 3
    assert store._state()["member_index_revision"] == 2


def test_missing_public_archive_degrades_to_r0(tmp_path):
    """归档被清理后仍能只装会员，不因缺文件整轮失败。"""
    base = {"base.bin": b"base"}
    write_files(tmp_path / "system", base)
    store = UpdateStore(tmp_path, "0.15.0")
    manifest, archive = make_manifest("0.15.0", 3, base, {"base.bin": b"public3"})
    store.install(manifest, archive, activate=lambda *a: None)
    for item in (store.root / "public/r3").iterdir():
        (item / "update.zip").unlink()
    store.install(member_files={"member.bin": b"member"},
                  member_metadata={"config_version": 2}, activate=lambda *a: None)
    assert (tmp_path / "system/base.bin").read_bytes() == b"base"
    assert (tmp_path / "system/member.bin").read_bytes() == b"member"
    assert store._state()["revision"] == 0


def _read_dacl(path: Path) -> tuple[bool, str]:
    """读取 Windows 路径的 DACL 保护标志（SE_DACL_PROTECTED）与 SDDL 字符串。"""
    import ctypes
    from ctypes import wintypes

    advapi32 = ctypes.WinDLL("advapi32", use_last_error=True)
    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    advapi32.GetNamedSecurityInfoW.argtypes = (
        wintypes.LPWSTR, ctypes.c_int, wintypes.DWORD,
        ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(ctypes.c_void_p), ctypes.POINTER(ctypes.c_void_p),
        ctypes.POINTER(ctypes.c_void_p),
    )
    advapi32.GetNamedSecurityInfoW.restype = wintypes.DWORD
    advapi32.GetSecurityDescriptorControl.argtypes = (
        ctypes.c_void_p, ctypes.POINTER(wintypes.WORD), ctypes.POINTER(wintypes.DWORD),
    )
    advapi32.GetSecurityDescriptorControl.restype = wintypes.BOOL
    advapi32.ConvertSecurityDescriptorToStringSecurityDescriptorW.argtypes = (
        ctypes.c_void_p, wintypes.DWORD, wintypes.DWORD,
        ctypes.POINTER(ctypes.c_wchar_p), ctypes.POINTER(wintypes.ULONG),
    )
    advapi32.ConvertSecurityDescriptorToStringSecurityDescriptorW.restype = wintypes.BOOL
    kernel32.LocalFree.argtypes = (ctypes.c_void_p,)
    kernel32.LocalFree.restype = ctypes.c_void_p

    sd = ctypes.c_void_p()
    sddl = ctypes.c_wchar_p()
    try:
        code = advapi32.GetNamedSecurityInfoW(
            str(path), 1, 0x0004, None, None, None, None, ctypes.byref(sd))
        if code:
            raise ctypes.WinError(code)
        control = wintypes.WORD()
        revision = wintypes.DWORD()
        if not advapi32.GetSecurityDescriptorControl(
                sd, ctypes.byref(control), ctypes.byref(revision)):
            raise ctypes.WinError(ctypes.get_last_error())
        if not advapi32.ConvertSecurityDescriptorToStringSecurityDescriptorW(
                sd, 1, 0x0004, ctypes.byref(sddl), None):
            raise ctypes.WinError(ctypes.get_last_error())
        return bool(control.value & 0x1000), sddl.value or ""
    finally:
        if sddl.value:
            kernel32.LocalFree(ctypes.cast(sddl, ctypes.c_void_p))
        if sd.value:
            kernel32.LocalFree(sd)


@pytest.mark.skipif(sys.platform != "win32", reason="Windows DACL 继承仅适用于 win32")
def test_installed_system_inherits_parent_dacl_on_windows(tmp_path):
    """安装后的 system 目录必须继承父目录 DACL，不能因 0o700 变成受保护权限。"""
    base = {"app.yaml": b"old"}
    write_files(tmp_path / "system", base)
    store = UpdateStore(tmp_path, "0.15.0")
    manifest, archive = make_manifest(
        "0.15.0", 1, base, {"layouts/android.yaml": b"layout"})
    store.install(manifest, archive, activate=lambda *a: None)

    sibling = tmp_path / "sibling"
    sibling.mkdir()
    _, sibling_sddl = _read_dacl(sibling)
    system_protected, system_sddl = _read_dacl(tmp_path / "system")
    layouts_protected, layouts_sddl = _read_dacl(tmp_path / "system/layouts")

    assert system_protected is False
    assert layouts_protected is False
    assert system_sddl == sibling_sddl
    assert layouts_sddl == sibling_sddl
    assert not list((tmp_path / "updates").glob("candidate-*"))


def test_first_install_after_pending_creates_r0_zip(tmp_path):
    """state.json 仅有 pending 暂存时，首次安装仍应建立原始 r0.zip。"""
    base = {"app.yaml": b"delay: 1"}
    write_files(tmp_path / "system", base)
    store = UpdateStore(tmp_path, "0.16.5")
    store.mark_pending(public=(1, "a" * 64))
    manifest, archive = make_manifest("0.16.5", 1, base, {"app.yaml": b"delay: 2"})
    store.install(manifest, archive, activate=lambda *a: None)
    assert unpack((store.root / "r0.zip").read_bytes()) == base
    assert (tmp_path / "system/app.yaml").read_bytes() == b"delay: 2"


def test_missing_r0_with_existing_update_state_does_not_recreate_from_modified_system(tmp_path):
    """已有更新记录时若 r0.zip 丢失，不得拿已改写过的 system 重新生成 r0.zip。"""
    base = {"app.yaml": b"base"}
    write_files(tmp_path / "system", base)
    store = UpdateStore(tmp_path, "0.16.5")
    m1, a1 = make_manifest("0.16.5", 1, base, {"app.yaml": b"r1"})
    store.install(m1, a1, activate=lambda *a: None)
    r0_path = store.root / "r0.zip"
    assert r0_path.is_file()
    r0_path.unlink()

    m2, a2 = make_manifest("0.16.5", 2, base, {"app.yaml": b"r2"})
    store.install(m2, a2, activate=lambda *a: None)
    assert (tmp_path / "system/app.yaml").read_bytes() == b"r2"
    assert not r0_path.exists()


def test_corrupt_r0_with_existing_update_state_is_not_overwritten(tmp_path):
    """已有更新记录时若 r0.zip 损坏，仍可继续安装更新且不拿改写过的 system 覆盖 r0.zip。"""
    base = {"app.yaml": b"base"}
    write_files(tmp_path / "system", base)
    store = UpdateStore(tmp_path, "0.16.5")
    m1, a1 = make_manifest("0.16.5", 1, base, {"app.yaml": b"r1"})
    store.install(m1, a1, activate=lambda *a: None)
    r0_path = store.root / "r0.zip"
    r0_path.write_bytes(b"not-a-zip")

    m2, a2 = make_manifest("0.16.5", 2, base, {"app.yaml": b"r2"})
    store.install(m2, a2, activate=lambda *a: None)
    assert (tmp_path / "system/app.yaml").read_bytes() == b"r2"
    assert r0_path.read_bytes() == b"not-a-zip"
