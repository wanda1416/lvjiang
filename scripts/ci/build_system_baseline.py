"""复制统一官方预置（LF 归一）；不读取也不写入 local/session。"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from lvjiang._version import __version__  # noqa: E402
from lvjiang.core.paths import get_config_system_dir  # noqa: E402
from lvjiang.core.updates.bundle import read_tree, series, tree_digest  # noqa: E402
from lvjiang.core.updates.preset_sources import (  # noqa: E402
    excluded_files,
    format_excluded,
    normalize_tree,
    present_files,
    tracked_files,
)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("destination", type=Path)
    args = parser.parse_args()
    system = get_config_system_dir(args.destination)
    if system.exists() and any(system.iterdir()):
        raise ValueError("请使用空的打包目标，不能覆盖用户 system")
    source = get_config_system_dir()
    include = tracked_files(ROOT, "config/system")
    if include is None:
        print("非 git 工作区：按磁盘内容建立预置基底，未启用跟踪文件过滤")
        files = read_tree(source)
    else:
        message = format_excluded(
            "config/system", excluded_files(present_files(source), include))
        if message:
            print(message)
        files = read_tree(source, only=include)
        missing = sorted(set(include) - files.keys())
        if missing:
            raise ValueError(f"官方预置缺少文件: {missing[0]}")
    normalized = normalize_tree(files)
    for name, data in normalized.items():
        path = system / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data)
    print(f"官方预置 {series(__version__)}: {len(normalized)} 个文件 ({tree_digest(normalized)})")


if __name__ == "__main__":
    main()
