"""构建期预置受管插件种子目录（供 PC 发行包在首次启动时种子化到 ``plugins/``）。

将指定插件源仓库（如 ``plugins/yysls-plugins`` submodule）中选定的插件以
``origin="git"`` 形式物化到 ``<output>/installed/<id>/<ver>-<short8>/`` 与
``<output>/state.json``。用户安装后开箱即用，且可直接通过插件中心热更新，
不再与宿主本体版本绑定。
"""
from __future__ import annotations

import argparse
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SRC_ROOT = ROOT / "src"
if str(SRC_ROOT) not in sys.path:
    sys.path.insert(0, str(SRC_ROOT))

from lvjiang.runtime.plugins.manifest import (  # noqa: E402
    MANIFEST_FILENAME,
    parse_manifest_toml,
)
from lvjiang.runtime.plugins.store import (  # noqa: E402
    ManagedPluginRecord,
    install_plugin_dir,
)


def _read_git_head(repo_dir: Path) -> str:
    try:
        proc = subprocess.run(
            ["git", "-C", str(repo_dir), "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            check=False,
            timeout=10,
        )
        if proc.returncode == 0:
            return proc.stdout.strip()
    except OSError:
        pass
    return ""


def _discover_source_plugins(source: Path) -> dict[str, Path]:
    found: dict[str, Path] = {}
    if not source.is_dir():
        return found
    for entry in sorted(source.iterdir(), key=lambda p: p.name.lower()):
        if not entry.is_dir():
            continue
        manifest_file = entry / MANIFEST_FILENAME
        if not manifest_file.is_file() or not (entry / "__init__.py").is_file():
            continue
        manifest = parse_manifest_toml(
            manifest_file.read_text(encoding="utf-8"),
            root_path=entry,
            source="managed",
        )
        found[manifest.id] = entry
    return found


def preinstall(
    source: Path,
    output: Path,
    *,
    git_url: str,
    git_ref: str = "",
    git_commit: str = "",
    include: tuple[str, ...] = (),
) -> list[ManagedPluginRecord]:
    """把 ``source`` 中选定的插件预安装为 ``output`` 下的受管种子槽位。"""
    discovered = _discover_source_plugins(source)
    if not discovered:
        return []

    selected_ids = (
        [pid for pid in include if pid in discovered]
        if include
        else sorted(discovered.keys(), key=str.lower)
    )
    if not selected_ids:
        return []

    commit = git_commit.strip() or _read_git_head(source)
    output.mkdir(parents=True, exist_ok=True)
    records: list[ManagedPluginRecord] = []
    for pid in selected_ids:
        plugin_dir = discovered[pid]
        rec = install_plugin_dir(
            plugin_dir,
            root=output,
            origin="git",
            git_url=git_url,
            git_ref=git_ref,
            git_subpath=plugin_dir.name,
            git_commit=commit,
        )
        records.append(rec)
    return records


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="构建期预置受管插件种子目录")
    parser.add_argument(
        "--source",
        type=Path,
        default=ROOT / "plugins" / "yysls-plugins",
        help="插件源目录（默认 plugins/yysls-plugins）",
    )
    parser.add_argument("--output", type=Path, required=True, help="种子输出目录（如 dist/lvjiang/data/plugins_seed）")
    parser.add_argument("--git-url", required=True, help="用于后续热更新的远端 Git 仓库 URL")
    parser.add_argument("--git-ref", default="", help="可选 Git 分支或标签（默认追踪远端默认分支）")
    parser.add_argument("--git-commit", default="", help="可选源 commit SHA（默认读取源仓库 HEAD）")
    parser.add_argument(
        "--include",
        default="",
        help="逗号分隔的插件 id 白名单；留空表示安装源目录下全部合法插件",
    )
    args = parser.parse_args(argv)

    if not args.source.is_dir():
        print(f"[preinstall] 错误：插件源目录不存在: {args.source}（请确认已拉取 git submodule）", file=sys.stderr)
        return 1

    include = tuple(p.strip() for p in args.include.split(",") if p.strip())
    records = preinstall(
        args.source,
        args.output,
        git_url=args.git_url,
        git_ref=args.git_ref,
        git_commit=args.git_commit,
        include=include,
    )
    if not records:
        print(f"[preinstall] 错误：未在 {args.source} 中找到可预置插件（请确认 submodule 已初始化）", file=sys.stderr)
        return 1
    if include:
        installed_ids = {rec.id for rec in records}
        missing = [pid for pid in include if pid not in installed_ids]
        if missing:
            print(f"[preinstall] 错误：缺少预期预置插件: {', '.join(missing)}", file=sys.stderr)
            return 1
    for rec in records:
        print(f"[preinstall] {rec.id} {rec.version} -> {rec.directory}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
