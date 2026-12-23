"""插件命名空间包。

内置插件是本包的子包（``lvjiang/apps/<name>/``）；外置默认目录
``<PROJECT_ROOT>/plugins/`` 追加到本包搜索路径，``-reg name@path`` 的任意目录与
``plugins/<name>.zip``（先展开成同名目录再挂载）由宿主加载器显式挂载。
"""
from __future__ import annotations

from ..runtime.plugins import _DEFAULT_PLUGINS_ROOT

if _DEFAULT_PLUGINS_ROOT.is_dir() and str(_DEFAULT_PLUGINS_ROOT) not in __path__:
    __path__ = [*__path__, str(_DEFAULT_PLUGINS_ROOT)]
