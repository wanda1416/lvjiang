"""历史版本正文缓存：内存 + ``_cache`` 磁盘两层，同一内容只下载一次。

正文按内容寻址（云端只追加、sha 即内容），所以磁盘那份永远不陈旧；「清除同步」
会把两层一起清掉。
"""
from __future__ import annotations

import gzip

import pytest

from lvjiang.core.paths import cache_directory
from lvjiang.core.sync import definition_sync
from lvjiang.core.sync.definition_sync import DefinitionVersion


def _sha(char: str) -> str:
    """真实的 64 位十六进制摘要（合成 sha 会被磁盘层跳过）。"""
    return char * 64


def _disk_file(sha: str):
    """磁盘文件名取摘要前 16 位，与实现一致。"""
    return cache_directory(None, "definition-versions", f"{sha[:16]}.gz")


@pytest.fixture(autouse=True)
def _clean_cache():
    definition_sync.reset_definition_cache()
    yield
    definition_sync.reset_definition_cache()
    definition_sync.clear_definition_sync_cache()


def _version(sha: str, text: str, version: int = 1) -> DefinitionVersion:
    return DefinitionVersion(
        version=version, sha256=sha, zipped=True,
        payload_base64=__import__("base64").b64encode(
            gzip.compress(text.encode("utf-8"))).decode("ascii"))


def test_same_content_is_downloaded_once():
    calls: list[int] = []

    def fetch() -> DefinitionVersion:
        calls.append(1)
        return _version("sha-a", "quota:\n- key: a\n")

    first = definition_sync.load_version_text("sha-a", fetch)
    second = definition_sync.load_version_text("sha-a", fetch)

    assert first == second == "quota:\n- key: a\n"
    assert len(calls) == 1


def test_evicted_text_is_rehydrated_without_network():
    """文本被 LRU 淘汰后仍留着 gzip 字节：再取时本地解压，不再联网。"""
    for index in range(definition_sync._TEXT_LIMIT + 1):
        sha = f"sha-{index}"
        definition_sync.load_version_text(
            sha, lambda i=index, s=sha: _version(s, f"quota:\n- key: k{i}\n"))

    def forbidden() -> DefinitionVersion:
        raise AssertionError("不应重新下载")

    text = definition_sync.load_version_text("sha-0", forbidden)

    assert text == "quota:\n- key: k0\n"


def test_payload_cache_keeps_a_bounded_number_of_versions():
    for index in range(definition_sync._PAYLOAD_LIMIT + 2):
        sha = f"sha-{index}"
        definition_sync.load_version_text(
            sha, lambda i=index, s=sha: _version(s, f"quota:\n- key: k{i}\n"))

    assert len(definition_sync._payloads) == definition_sync._PAYLOAD_LIMIT
    assert "sha-0" not in definition_sync._payloads


def test_reset_drops_everything():
    definition_sync.load_version_text("sha-a", lambda: _version("sha-a", "quota: []\n"))
    definition_sync.diff_version_texts("sha-a", "sha-b", "quota: []\n", "quota: []\n")

    definition_sync.reset_definition_cache()

    assert definition_sync._payloads == {}
    assert definition_sync._diffs == {}


def test_diff_for_the_same_sha_pair_is_computed_once(monkeypatch):
    calls = {"n": 0}
    original = definition_sync.diff_texts

    def counted(old, new):
        calls["n"] += 1
        return original(old, new)

    monkeypatch.setattr(definition_sync, "diff_texts", counted)
    first = definition_sync.diff_version_texts("a", "b", "quota: []\n", "quota: []\n")
    second = definition_sync.diff_version_texts("a", "b", "quota: []\n", "quota: []\n")

    assert calls["n"] == 1
    assert first is second


def test_clear_sync_cache_also_resets_versions():
    definition_sync.load_version_text("sha-a", lambda: _version("sha-a", "quota: []\n"))

    definition_sync.clear_definition_sync_cache()

    assert definition_sync._payloads == {}


def test_disk_cache_survives_restart():
    """内存清空（等价于重启）后仍能从 ``_cache`` 命中，一次网络都不发。"""
    sha = _sha("a")
    text = "quota:\n- key: a\n"
    definition_sync.load_version_text(sha, lambda: _version(sha, text))
    assert _disk_file(sha).is_file()

    definition_sync.reset_definition_cache()

    def forbidden() -> DefinitionVersion:
        raise AssertionError("磁盘已命中，不应重新下载")

    assert definition_sync.load_version_text(sha, forbidden) == text


def test_corrupt_disk_file_is_dropped_and_refetched():
    """gzip CRC 就是完整性校验：坏文件删掉、回落联网，并把好的一份写回去。"""
    sha = _sha("b")
    text = "quota:\n- key: b\n"
    path = _disk_file(sha)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"not-a-gzip")
    calls: list[int] = []

    def fetch() -> DefinitionVersion:
        calls.append(1)
        return _version(sha, text)

    assert definition_sync.load_version_text(sha, fetch) == text
    assert calls == [1]
    assert gzip.decompress(path.read_bytes()).decode("utf-8") == text


def test_synthetic_sha_never_touches_disk():
    """非 64 位十六进制摘要（用例里的合成 sha）不落盘——既防路径穿越也无价值。"""
    definition_sync.load_version_text("sha-a", lambda: _version("sha-a", "quota: []\n"))

    root = cache_directory(None, "definition-versions")
    assert not root.exists() or not list(root.iterdir())


def test_disk_file_name_is_the_short_digest_prefix():
    """文件名只占摘要前 16 位（+ .gz）：目录里一眼认得出来，完整 sha 只做内存键。"""
    sha = _sha("e")
    definition_sync.load_version_text(sha, lambda: _version(sha, "quota: []\n"))

    names = [path.name for path in cache_directory(None, "definition-versions").iterdir()]
    assert names == [f"{sha[:16]}.gz"]
    assert len(names[0]) == 19


def test_disk_cache_keeps_at_most_the_cloud_list_limit():
    """盘上份数与云端列表上限一致（100），超出按 mtime 淘汰。"""
    for index in range(definition_sync._DISK_LIMIT + 2):
        sha = f"{index:016x}" * 4          # 前 16 位各不相同，才落成不同文件
        definition_sync.load_version_text(
            sha, lambda s=sha, i=index: _version(s, f"quota:\n- key: k{i}\n"))
        definition_sync.reset_definition_cache()

    files = list(cache_directory(None, "definition-versions").glob("*.gz"))
    assert len(files) == definition_sync._DISK_LIMIT


def test_reset_keeps_disk_but_clear_sync_cache_wipes_it():
    """两个清理入口语义分开：reset 只清内存，清除同步才连盘一起清。"""
    sha = _sha("c")
    definition_sync.load_version_text(sha, lambda: _version(sha, "quota: []\n"))
    path = _disk_file(sha)

    definition_sync.reset_definition_cache()
    assert path.is_file()

    definition_sync.clear_definition_sync_cache()
    assert not path.exists()


def test_write_failure_keeps_text_usable(monkeypatch):
    """磁盘写不了只影响下次多下一次下载，本次照样返回文本。"""
    sha = _sha("d")
    text = "quota: []\n"

    def boom(*args, **kwargs):
        raise OSError("disk full")

    monkeypatch.setattr(definition_sync, "atomic_write_bytes", boom)

    assert definition_sync.load_version_text(sha, lambda: _version(sha, text)) == text
