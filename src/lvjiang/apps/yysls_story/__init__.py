"""燕云剧情插件（yysls_story）：剧情选项文案库 + 自动剧情内置函数。

原来的 ``lvjiang.core.story``「通用工具」，现在是独立插件：只有燕云的剧情
跳过工作流在用它——选项文案是游戏内容，识别区域是燕云的对话场景。整块能力
集中在**本目录**，声明依赖 ``yysls`` 插件：

- ``requires = ["yysls"]``（见 ``plugin.toml``）：单独加载或排在 yysls 之前都会在
  注册期明确报错，而不是半工作状态；
- 菜单入口「自动剧情」通过 ``require_plugin_menu(menubar, "yysls")`` 注入
  燕云插件创建的「燕云」菜单（与 ``yysls_premium`` 的「采集录制」同款）；
- 配置目录 ``yysls_story/auto_plot/``，content_version 由本插件在 ``plugin.toml``
  的 ``[[config_policy.versioned_dirs]]`` 声明，core 不认识任何剧情目录。

本包顶层**不得** import PyQt6：设备端装配 hooks 时会导入内置函数模块，
编辑器对话框单独放在 ``.dialog``，由菜单构建器延迟导入。
"""

from __future__ import annotations

# 纯逻辑接口继续从包内子模块转出，供测试与 .wf 内置函数使用；
# 这里不转出 .dialog（Qt）。
from .core.matching import MatchResult, match, normalize, pick_answer, similarity
from .core.models import (
    AUTO_PLOT_DIR,
    DEFAULT_THRESHOLD,
    StoryDoc,
    StoryEntry,
    delete_entry,
    delete_group,
    list_groups,
    load_all,
    load_group,
    save_group,
    set_group_threshold,
    upsert_entry,
)

__all__ = [
    "AUTO_PLOT_DIR",
    "DEFAULT_THRESHOLD",
    "MatchResult",
    "StoryDoc",
    "StoryEntry",
    "delete_entry",
    "delete_group",
    "list_groups",
    "load_all",
    "load_group",
    "match",
    "normalize",
    "pick_answer",
    "save_group",
    "set_group_threshold",
    "similarity",
    "upsert_entry",
]

