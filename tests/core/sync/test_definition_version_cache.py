"""历史版本正文缓存：按 sha 命中，同一内容只下载一次，登出/清水位时清空。"""
from __future__ import annotations

import gzip

import pytest

from lvjiang.core.sync import definition_sync
from lvjiang.core.sync.definition_sync import DefinitionVersion


@pytest.fixture(autouse=True)
def _clean_cache():
    definition_sync.reset_definition_cache()
    yield
    definition_sync.reset_definition_cache()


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
