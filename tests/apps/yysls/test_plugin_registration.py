"""yysls 作为内置插件的注册声明：随包发现、Tab 与工作流范围。"""
from lvjiang.runtime.plugins import builtin_app_ids, discover_app_ids, discover_manifest


def test_yysls_is_a_discovered_builtin_app():
    assert "yysls" in builtin_app_ids()
    assert "yysls" in discover_app_ids()


def test_builtin_app_does_not_include_optional_gather():
    manifest = discover_manifest("yysls")
    assert manifest is not None
    workflow_ids = {wf_id for wf_id, _ in manifest.core.workflows}
    assert "auto_gather" not in workflow_ids
    assert [tab.label for tab in manifest.ui.left_tabs] == ["调律"]
