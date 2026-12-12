"""把 ``plugins/`` 下的插件打成「一个插件一个」压缩包，放进发行目录。

宿主同时接受 ``plugins/<name>/`` 与 ``plugins/<name>.zip``：压缩包在加载时展开成
同名目录。发行包按后者分发，装卸只动一个文件，多个插件各占一个包，互不影响。

包内保留 ``<name>/`` 前缀（即把插件目录本身压进 zip），并剔除缓存与字节码；
插件源码、i18n 词表与工作流资源必须完整保留。
"""
from __future__ import annotations

import argparse
import zipfile
from pathlib import Path

#: 不进发行包的内容：缓存、字节码与版本库元数据。
EXCLUDED_PARTS = frozenset({"__pycache__", ".pytest_cache", ".mypy_cache", ".ruff_cache", ".git"})
EXCLUDED_SUFFIXES = frozenset({".pyc", ".pyo"})


def plugin_directories(source: Path) -> list[Path]:
    """插件目录：带 ``__init__.py`` 的子目录，与宿主「目录即插件」的识别一致。"""
    return sorted(
        (entry for entry in source.iterdir()
         if entry.is_dir() and (entry / "__init__.py").is_file()),
        key=lambda entry: entry.name.lower(),
    )


def build(source: Path, output: Path) -> list[Path]:
    """为每个插件目录写一个 ``<name>.zip``，返回生成的压缩包列表。"""
    output.mkdir(parents=True, exist_ok=True)
    archives: list[Path] = []
    for directory in plugin_directories(source):
        archive = output / f"{directory.name}.zip"
        with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED) as bundle:
            for path in sorted(directory.rglob("*"), key=lambda item: item.as_posix()):
                relative = path.relative_to(directory)
                if not path.is_file():
                    continue
                if EXCLUDED_PARTS.intersection(relative.parts):
                    continue
                if path.suffix in EXCLUDED_SUFFIXES:
                    continue
                bundle.write(path, f"{directory.name}/{relative.as_posix()}")
        archives.append(archive)
    return archives


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="把外置插件打成独立的压缩包")
    parser.add_argument("--source", type=Path, default=Path("plugins"))
    parser.add_argument("--output", type=Path, required=True)
    args = parser.parse_args(argv)
    if not args.source.is_dir():
        print(f"[plugins] 没有插件目录，跳过: {args.source}")
        return 0
    for archive in build(args.source, args.output):
        print(f"[plugins] {archive}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
