"""The VS Code server must agree with runtime workflow import semantics."""

import asyncio
import importlib.util
from pathlib import Path
from types import SimpleNamespace

import pytest

from lvjiang.workflows.grammar import parse_text


@pytest.fixture(scope="module")
def wf_server():
    root = Path(__file__).resolve().parents[2]
    source = root / "editors/vscode/lvjiang-wf/server/server.py"
    spec = importlib.util.spec_from_file_location("wf_language_server_under_test", source)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    try:
        yield module
    finally:
        # server.py 按独立进程设计：模块级 LanguageServer 构造时自建事件循环并
        # set_event_loop，正常由 start_io 退出时 shutdown 关闭。测试只导入不启动，
        # 必须在这里收尾；否则循环及其自管道 socketpair 留到 GC 时才回收，
        # ResourceWarning 会在同一 worker 里随机落到后面某条用例上被判失败。
        module.server.shutdown()
        asyncio.set_event_loop(None)


@pytest.fixture
def parse_cache_server(wf_server):
    wf_server._parse_snapshot.cache_clear()
    yield wf_server
    wf_server._parse_snapshot.cache_clear()


def test_buffer_parse_returns_independent_ast(parse_cache_server):
    """修改某次返回的过程和内部指令，不能污染其它编辑功能的解析结果。"""
    text = "def navigate()\n    return 1\nend\n"
    first = parse_cache_server._parse_cached(text)
    second = parse_cache_server._parse_cached(text)
    first.procs["navigate"].body.clear()
    first.procs.clear()
    third = parse_cache_server._parse_cached(text)
    assert set(second.procs) == set(third.procs) == {"navigate"}
    assert len(second.procs["navigate"].body) == 1
    assert len(third.procs["navigate"].body) == 1


def test_editing_same_line_reuses_fallback_parse(
    parse_cache_server, monkeypatch: pytest.MonkeyPatch,
):
    """连续输入不完整调用时，复用相同备用文本并保持过程补全可用。"""
    parsed_texts = []
    original_parse = parse_cache_server.parse_text

    def counted_parse(text):
        parsed_texts.append(text)
        return original_parse(text)

    monkeypatch.setattr(parse_cache_server, "parse_text", counted_parse)
    prefix = "def navigate()\n    return 1\nend\n"
    first = parse_cache_server._parse_for_editing(prefix + "call navigate(\n", 3)
    second = parse_cache_server._parse_for_editing(prefix + "call navigate(1\n", 3)
    assert set(first.procs) == set(second.procs) == {"navigate"}
    assert parsed_texts == [
        prefix + "call navigate(\n",
        prefix + "# editing\n",
        prefix + "call navigate(1\n",
    ]


def test_imports_use_workflows_root_and_resolve_calls(
    wf_server, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path / "config/system/workflows"
    imported = root / "subcall/navigation.wf"
    imported.parent.mkdir(parents=True)
    imported.write_text("def navigate($target)\n    return $target\nend\n",
                        encoding="utf-8")
    source = root / "subcall/login.wf"
    source.write_text('import "subcall/navigation.wf"\ncall navigate("home")\n',
                      encoding="utf-8")

    class Resolver:
        def resolve_read(self, rel_path: str) -> Path | None:
            path = root.parent / rel_path
            return path if path.is_file() else None

    monkeypatch.setattr(wf_server, "get_resolver", lambda: Resolver())
    program = parse_text(source.read_text(encoding="utf-8"))
    procs, sources, problems = wf_server._load_import_graph(program, source)
    assert problems == []
    assert sources["navigate"] == imported
    assert wf_server._check_call_exists(program, procs) == []
    assert wf_server._check_proc_param_count(program, procs) == []


def test_import_graph_reports_missing_file_and_bad_argument_count(
    wf_server, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path / "workflows"
    root.mkdir()
    imported = root / "navigation.wf"
    imported.write_text("def navigate($target)\n    return $target\nend\n",
                        encoding="utf-8")

    class Resolver:
        def resolve_read(self, rel_path: str) -> Path | None:
            path = tmp_path / rel_path
            return path if path.is_file() else None

    monkeypatch.setattr(wf_server, "get_resolver", lambda: Resolver())
    program = parse_text('import "navigation.wf"\nimport "gone.wf"\ncall navigate()\n')
    procs, _, problems = wf_server._load_import_graph(program, root / "main.wf")
    assert len(problems) == 1
    assert "gone.wf" in problems[0].message
    assert wf_server._check_call_exists(program, procs) == []
    assert len(wf_server._check_proc_param_count(program, procs)) == 1


def test_completion_and_definition_follow_imported_proc(
    wf_server, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path / "workflows"
    root.mkdir()
    imported = root / "helpers.wf"
    imported.write_text("def navigate($target)\n    return $target\nend\n",
                        encoding="utf-8")
    source = root / "main.wf"
    content = 'import "helpers.wf"\ncall nav\n'

    class Resolver:
        def resolve_read(self, rel_path: str) -> Path | None:
            path = tmp_path / rel_path
            return path if path.is_file() else None

    monkeypatch.setattr(wf_server, "get_resolver", lambda: Resolver())
    monkeypatch.setattr(wf_server, "_get_scene_registry", lambda: None)
    monkeypatch.setattr(wf_server, "server", SimpleNamespace(
        workspace=SimpleNamespace(get_text_document=lambda uri: SimpleNamespace(source=content))))
    document = SimpleNamespace(uri=source.as_uri())
    completion = wf_server.on_completion(SimpleNamespace(
        text_document=document, position=SimpleNamespace(line=1, character=8)))
    assert "navigate" in [item.label for item in completion]

    monkeypatch.setattr(wf_server.server.workspace, "get_text_document",
                        lambda uri: SimpleNamespace(source=content.replace("call nav", "call navigate()")))
    location = wf_server.on_definition(SimpleNamespace(
        text_document=document, position=SimpleNamespace(line=1, character=8)))
    assert location is not None
    assert location.uri == imported.as_uri()
    assert location.range.start.line == 0


def test_invalid_metadata_is_reported_even_when_dsl_parses(
    wf_server, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    published: list = []
    monkeypatch.setattr(wf_server, "server", SimpleNamespace(
        publish_diagnostics=lambda uri, diagnostics: published.extend(diagnostics)))
    monkeypatch.setattr(wf_server, "_get_scene_registry", lambda: None)
    monkeypatch.setattr(wf_server, "_check_layout_refs", lambda program: [])
    wf_server._validate_and_publish(
        (tmp_path / "main.wf").as_uri(), "#% name: [\nwait 1\n")
    assert any("元数据" in item.message for item in published)


def test_unsaved_import_uses_open_buffer(
    wf_server, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    root = tmp_path / "workflows"
    root.mkdir()
    imported = root / "helpers.wf"
    imported.write_text("def old()\n    return 1\nend\n", encoding="utf-8")

    class Resolver:
        def resolve_read(self, rel_path: str) -> Path | None:
            path = tmp_path / rel_path
            return path if path.is_file() else None

    monkeypatch.setattr(wf_server, "get_resolver", lambda: Resolver())
    wf_server._open_documents[imported] = (
        imported.as_uri(), "def fresh()\n    return 1\nend\n")
    try:
        program = parse_text('import "helpers.wf"\ncall fresh()\n')
        procs, _, problems = wf_server._load_import_graph(program, root / "main.wf")
        assert problems == []
        assert "fresh" in procs
        assert "old" not in procs
        assert wf_server._check_call_exists(program, procs) == []
    finally:
        wf_server._open_documents.pop(imported)
        wf_server._import_cache.pop(imported, None)


def test_find_references_uses_resolved_process_identity(
    wf_server, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from lvjiang.workflows import file_tree

    root = tmp_path / "workflows"
    root.mkdir()
    imported = root / "helpers.wf"
    imported.write_text("def navigate()\n    return 1\nend\n", encoding="utf-8")
    source = root / "main.wf"
    content = 'import "helpers.wf"\ncall navigate()\n'
    source.write_text(content, encoding="utf-8")

    class Resolver:
        def resolve_read(self, rel_path: str) -> Path | None:
            path = tmp_path / rel_path
            return path if path.is_file() else None

    monkeypatch.setattr(wf_server, "get_resolver", lambda: Resolver())
    monkeypatch.setattr(file_tree, "list_workflow_files", lambda: [
        SimpleNamespace(rel_path="helpers.wf"),
        SimpleNamespace(rel_path="main.wf"),
    ])
    monkeypatch.setattr(wf_server, "server", SimpleNamespace(
        workspace=SimpleNamespace(get_text_document=lambda uri: SimpleNamespace(source=content))))
    params = SimpleNamespace(
        text_document=SimpleNamespace(uri=source.as_uri()),
        position=SimpleNamespace(line=1, character=7),
        context=SimpleNamespace(include_declaration=True))
    locations = wf_server.on_references(params)
    assert {(item.uri, item.range.start.line) for item in locations} == {
        (source.as_uri(), 1), (imported.as_uri(), 0),
    }


def test_valid_identifier_similar_to_keyword_has_no_warning(
    wf_server, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    published: list = []
    monkeypatch.setattr(wf_server, "server", SimpleNamespace(
        publish_diagnostics=lambda uri, diagnostics: published.extend(diagnostics)))
    monkeypatch.setattr(wf_server, "_get_scene_registry", lambda: None)
    monkeypatch.setattr(wf_server, "_check_layout_refs", lambda program: [])
    wf_server._validate_and_publish(
        (tmp_path / "main.wf").as_uri(),
        "def logo()\n    return 1\nend\ncall logo()\n")
    assert published == []


def _registry_stub(scenes: dict) -> SimpleNamespace:
    """最小场景注册表替身：只需场景清单与按 key 取场景。"""
    return SimpleNamespace(
        all_scene_keys=lambda: list(scenes),
        all_scenes=lambda: dict(scenes),
        get_scene=lambda key: scenes.get(key),
    )


def test_non_ascii_entity_key_gets_an_actionable_hint(parse_cache_server) -> None:
    """DSL 的 NAME 允许中文，但场景定义的 key 只收小写字母数字下划线。

    不提示的话，人看到的是「布局里没绑」，于是去翻布局而不是改 key。
    """
    wf_server = parse_cache_server
    registry = _registry_stub({
        "settings": SimpleNamespace(regions=[], points=[], panels=[])})

    diagnostics = wf_server._check_entity_key_charset(
        parse_text('click [settings].[确认]\n'), registry)

    assert len(diagnostics) == 1
    assert "小写字母" in diagnostics[0].message


def test_defined_entity_keys_never_get_the_charset_hint(parse_cache_server) -> None:
    """手写的合法中文 key 照常生效，不制造噪声。"""
    wf_server = parse_cache_server
    registry = _registry_stub({"settings": SimpleNamespace(
        regions=[SimpleNamespace(key="确认")], points=[], panels=[])})

    assert wf_server._check_entity_key_charset(
        parse_text('click [settings].[确认]\n'), registry) == []


def test_procedure_rename_checks_collisions_and_edits_only_symbols(
    wf_server, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    from lvjiang.workflows import file_tree

    root = tmp_path / "workflows"
    root.mkdir()
    imported = root / "helpers.wf"
    imported.write_text("def navigate()\n    return 1\nend\n", encoding="utf-8")
    source = root / "main.wf"
    content = 'import "helpers.wf"\n# navigate is a comment\ncall navigate()\n'
    source.write_text(content, encoding="utf-8")
    unrelated = root / "unrelated.wf"
    unrelated.write_text("def navigate()\n    return 2\nend\ncall navigate()\n",
                         encoding="utf-8")

    class Resolver:
        def resolve_read(self, rel_path: str) -> Path | None:
            path = tmp_path / rel_path
            return path if path.is_file() else None

    monkeypatch.setattr(wf_server, "get_resolver", lambda: Resolver())
    monkeypatch.setattr(file_tree, "list_workflow_files", lambda: [
        SimpleNamespace(rel_path="helpers.wf"),
        SimpleNamespace(rel_path="main.wf"),
        SimpleNamespace(rel_path="unrelated.wf"),
    ])
    monkeypatch.setattr(wf_server, "server", SimpleNamespace(
        workspace=SimpleNamespace(get_text_document=lambda uri: SimpleNamespace(source=content))))
    params = SimpleNamespace(
        text_document=SimpleNamespace(uri=source.as_uri()),
        position=SimpleNamespace(line=2, character=7), new_name="travel")
    edit = wf_server.on_rename(params)
    assert edit is not None
    assert set(edit.changes) == {source.as_uri(), imported.as_uri()}
    assert len(edit.changes[source.as_uri()]) == 1
    assert edit.changes[source.as_uri()][0].range.start.line == 2
    assert source.read_text(encoding="utf-8") == content  # LSP proposes edits only
    params.position.line = 1
    assert wf_server.on_rename(params) is None  # text in a comment is not a symbol
    params.position.line = 2

    imported.write_text("def navigate()\n    return 1\nend\ndef travel()\n    return 2\nend\n",
                        encoding="utf-8")
    assert wf_server.on_rename(params) is None


def _client_uri(path: Path) -> str:
    """Reproduce the URI form the VS Code client sends (drive colon as %3A)."""
    head, _, tail = path.as_uri().partition(":///")
    if len(tail) > 1 and tail[1] == ":":
        tail = tail[0] + "%3A" + tail[2:]
    return head + ":///" + tail


def test_definition_in_same_file_survives_client_encoded_uri(
    wf_server, tmp_path: Path, monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A call defined in the current file must still yield a usable location.

    The VS Code client encodes the Windows drive colon as %3A, which used to
    convert into a drive-relative path; as_uri() then raised ValueError and
    F12 on a locally defined procedure failed instead of navigating.
    """
    source = tmp_path / "main.wf"
    content = "def navigate($target)\n    return $target\nend\ncall navigate(1)\n"
    source.write_text(content, encoding="utf-8")

    monkeypatch.setattr(wf_server, "get_resolver", lambda: SimpleNamespace(
        resolve_read=lambda rel_path: None))
    monkeypatch.setattr(wf_server, "server", SimpleNamespace(
        workspace=SimpleNamespace(
            get_text_document=lambda uri: SimpleNamespace(source=content))))
    params = SimpleNamespace(
        text_document=SimpleNamespace(uri=_client_uri(source)),
        position=SimpleNamespace(line=3, character=7))
    location = wf_server.on_definition(params)
    assert location is not None
    assert wf_server._uri_to_path(location.uri).resolve() == source.resolve()
    assert location.range.start.line == 0


def _assert_selection_inside(symbol) -> None:
    """客户端会拒绝 selectionRange 不落在 fullRange 内的符号。"""
    full, selection = symbol.range, symbol.selection_range
    assert (full.start.line, full.start.character) <= (
        selection.start.line, selection.start.character)
    assert (selection.end.line, selection.end.character) <= (
        full.end.line, full.end.character)


def test_document_symbol_range_ignores_single_line_guards(parse_cache_server):
    """`if <条件> -> <语句>` 没有 end，不能让它把 def 的范围算窄到零宽区间。"""
    text = (
        "def outer($flag)\n"
        "    if $flag -> return 1\n"
        "    timeline\n"
        '        @0.0 press "S"\n'
        "    end\n"
        "    return 0\n"
        "end\n"
    )
    symbols = parse_cache_server._document_symbols(text)
    assert [s.name for s in symbols] == ["outer"]
    # def 的范围覆盖到自身的 end 行，单行守卫和 timeline 都不能干扰深度。
    assert symbols[0].range.start.line == 0
    assert symbols[0].range.end.line == 6
    _assert_selection_inside(symbols[0])


def test_folding_range_ignores_env_single_line_guard(parse_cache_server):
    # 单行 env:"..." -> 守卫没有 end，不应产出折叠区，也不应吃掉后续块的 end。
    guard_only = 'env:"android" -> log "hi"\n'
    only_ranges: list = []
    parse_cache_server._collect_block_ranges(
        parse_text(guard_only).body, only_ranges, guard_only.splitlines(),
    )
    assert only_ranges == []

    text = (
        'env:"android" -> log "hi"\n'
        "if $flag\n"
        '    log "ok"\n'
        "end\n"
    )
    program = parse_text(text)
    ranges: list = []
    parse_cache_server._collect_block_ranges(program.body, ranges, text.splitlines())
    assert len(ranges) == 1
    assert ranges[0].start_line > 0
    assert ranges[0].end_line == 3
