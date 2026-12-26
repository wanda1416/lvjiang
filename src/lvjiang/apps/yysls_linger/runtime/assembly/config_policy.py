"""向 core.config 声明袅袅之音清单 YAML 的合并策略与版本化跟踪。

`yysls/lingering.yaml` 路径属于已发布数据契约（system/local 均落在此处），
拆分插件后保持原路径不变。
"""
from __future__ import annotations

from .....runtime.plugins.registrar import ConfigPolicyRegistrar
from ...core.linger.catalog import LINGER_FILE


def register(cfg: ConfigPolicyRegistrar) -> None:
    """声明袅袅之音清单的注册表合并策略与版本化文件。"""
    cfg.registry_list(LINGER_FILE, ("*.items",), identity={"*.items": "id"})
    cfg.versioned_file(LINGER_FILE)
