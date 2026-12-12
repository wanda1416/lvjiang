"""上机前预检：设备端布局 × 暴露脚本 的静态引用校验（只解析，不执行）

设备端跑 .wf 时，引擎在进入执行阶段前会做两道静态校验：命名等待参数是否
已定义、脚本引用的场景/区域/坐标点/方向/面板是否已在当前布局绑定。这两道
过去只能等上机时才触发 —— 而实机失败的代价是游戏已经被点到别处去了。

本脚本在 PC 上按设备端同一条路径（plugins.ensure_loaded → _default_layout_name
→ _load_layout）装配引擎，再调 `WorkflowEngine.validate_only()` —— 它只跑解析 +
两道校验就返回，不产生任何点击，且判据与真正执行时共用同一份。

**布局按脚本自己的 `#% env` 选**：一个脚本只在它声明支持的平台上跑，拿别的
平台的布局去校验，会把「这个平台还没标定」误报成「脚本漏绑」（例如 android
专属脚本在桌面布局上必然一堆未绑定）；反过来只看一个布局也会漏掉另一个平台
的真实缺口。环境 → 布局的对应关系取布局清单里的 `env` 字段，别名布局（extends）
继承根布局的 env。

与 `tests/workflows/test_system_wf_refs_gate.py` 的分工：那边是 CI 门禁，固定只比
`config/system` 层（可复现）；这边走设备端真实发现路径 + session 活动布局，
能反映本机 `config/local` 影子文件带来的差异，上机前跑一次。

用法：
    .venv\\Scripts\\python.exe -X utf8 scripts/preflight/device_workflows.py
"""
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2] / "src"))

from lvjiang.core.config import load_user_config  # noqa: E402
from lvjiang.core.config.resolver import get_resolver  # noqa: E402
from lvjiang.core.layout.config import load_layout_entries  # noqa: E402
from lvjiang.runtime.ondevice.plugins import ensure_loaded  # noqa: E402
from lvjiang.runtime.ondevice.workflow_runner import (  # noqa: E402
    _default_layout_name,
    _load_layout,
)
from lvjiang.workflows.discovery import list_exposed_scripts  # noqa: E402
from lvjiang.workflows.engine import WorkflowEngine  # noqa: E402
from lvjiang.workflows.metadata import parse_metadata_file  # noqa: E402


def _entry_env(key: str, entries, depth: int = 0) -> str:
    """布局的环境 key；别名布局（extends）沿链继承根布局的声明。"""
    entry = entries.get(key)
    if entry is None or depth > 8:
        return ""
    if entry.env:
        return entry.env
    if entry.extends:
        return _entry_env(entry.extends, entries, depth + 1)
    return ""


def _layouts_for_env(env: str, entries, active: str) -> list[str]:
    """该环境下应校验的布局：会话活动布局属于该环境就用它，否则用该环境的根布局。

    只取一个布局是刻意的：同一环境的别名布局（如投屏 vs 直连）共用场景坐标，
    重复校验只会把同一批问题打印多遍。
    """
    if active and active in entries and _entry_env(active, entries) == env:
        return [active]
    for key, entry in entries.items():
        if _entry_env(key, entries) == env and not entry.extends:
            return [key]
    for key in entries:
        if _entry_env(key, entries) == env:
            return [key]
    return []


class _Validators:
    """按布局缓存「只校验」引擎：布局与用户配置的加载都很贵，别每个脚本重来。"""

    def __init__(self, user_config):
        self._user_config = user_config
        self._engines: dict[str, WorkflowEngine] = {}

    def get(self, layout_name: str) -> WorkflowEngine:
        engine = self._engines.get(layout_name)
        if engine is None:
            layout = _load_layout(layout_name)
            engine = WorkflowEngine(
                capture=None, ocr=None, input_ctrl=None, layout=layout,
                input_sim=self._user_config.input_sim,
                delay_params=self._user_config.delay_params,
                window_left=0, window_top=0,
            )
            self._engines[layout_name] = engine
        return engine


def _declared_envs(wf_path: Path, known_envs: list[str]) -> list[str]:
    """脚本声明支持的环境；未声明（子过程库、生命周期脚本）按全部环境校验。"""
    envs = list(parse_metadata_file(wf_path).get("env") or [])
    if not envs:
        return list(known_envs)
    return envs


def main() -> int:
    ensure_loaded()  # 注册插件的工作流实现与内置函数（设备端同一步）

    entries = load_layout_entries()
    active = _default_layout_name()
    known_envs = sorted({_entry_env(key, entries) for key in entries} - {""})
    if not known_envs:
        print("没有声明 env 的布局，无法按环境选择布局")
        return 1
    print(f"设备端活动布局: {active}（环境 {_entry_env(active, entries) or '未声明'}）")
    print(f"已知环境: {', '.join(known_envs)}")

    validators = _Validators(load_user_config())
    items = list_exposed_scripts()
    failed = 0
    for item in items:
        label = f"{item['id']} ({item['name']})"
        if item["class"] or not item["wf_file"]:
            # 类实现脚本在 Python 代码里引用坐标，DSL 静态引用收集器覆盖不到；
            # 系统层由 test_class_workflow_refs_gate.py 检查。
            print(f"  [跳过] {label} — 类实现，非 DSL 脚本")
            continue
        wf_path = get_resolver().resolve_read(f"workflows/{item['wf_file']}")
        if wf_path is None:
            failed += 1
            print(f"  [失败] {label} — 找不到脚本文件 {item['wf_file']}")
            continue
        envs = _declared_envs(wf_path, known_envs)
        targets: list[tuple[str, str]] = []
        for env in envs:
            layouts = _layouts_for_env(env, entries, active)
            if not layouts:
                print(f"  [跳过] {label} — 环境 {env} 没有可用布局")
                continue
            targets.extend((env, name) for name in layouts)
        if not targets:
            failed += 1
            print(f"  [失败] {label} — 声明的环境都没有可用布局: {envs}")
            continue

        ok = True
        for env, layout_name in targets:
            try:
                validators.get(layout_name).validate_only(wf_path)
            except Exception as e:
                ok = False
                failed += 1
                print(f"  [失败] {label} @ {env}（布局 {layout_name}）\n{e}")
        if ok:
            scope = "/".join(sorted({env for env, _ in targets}))
            print(f"  [通过] {label} — 环境 {scope}")

    print(f"\n合计 {len(items)} 项，静态校验失败 {failed} 项")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
