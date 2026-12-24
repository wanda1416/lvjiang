"""构建外置插件分发产物（``<id>-<version>-<abi>.zip`` + ``.meta.json``）。

同时服务本地命令行、CI 与 Admin 控制台（子进程脚本调用模式）：
- 纯 Python 插件直接打包为 ``py3-none-any``；
- 含 ``requirements.txt`` 且声明 ``vendor_dir`` 的插件（如后续拆出的 ``mcp_server``），
  可选将第三方依赖预装进 ``<vendor_dir>/`` 并剔除宿主已内置的公共包。
"""
from __future__ import annotations

import argparse
import io
import json
import shutil
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[2]
if str(ROOT / "src") not in sys.path:
    sys.path.insert(0, str(ROOT / "src"))

from lvjiang.runtime.plugins.bundle import (  # noqa: E402
    current_platform_abi,
    digest,
    validate_plugin_archive,
)
from lvjiang.runtime.plugins.deps import (  # noqa: E402
    collect_runtime_host_distributions,
)
from lvjiang.runtime.plugins.manifest import (  # noqa: E402
    MANIFEST_FILENAME,
    parse_manifest_toml,
)

EXCLUDED_PARTS = frozenset({
    "__pycache__",
    ".pytest_cache",
    ".mypy_cache",
    ".ruff_cache",
    ".git",
    "tests",
})
EXCLUDED_SUFFIXES = frozenset({".pyc", ".pyo"})


def discover_plugin_dirs(plugins_dir: Path) -> dict[str, Path]:
    """扫描 ``plugins_dir`` 下所有包含 ``__init__.py`` 与 ``plugin.toml`` 的插件目录。"""
    found: dict[str, Path] = {}
    if not plugins_dir.is_dir():
        return found
    for entry in sorted(plugins_dir.iterdir(), key=lambda p: p.name.lower()):
        if (
            entry.is_dir()
            and (entry / "__init__.py").is_file()
            and (entry / MANIFEST_FILENAME).is_file()
        ):
            found[entry.name] = entry
    return found


# 宿主已内置的公共包（含二进制扩展），打进插件 _vendor/ 时剔除，避免体积膨胀与 DLL 冲突
HOST_SHARED_VENDOR_TOPLEVEL = frozenset({
    "httpx",
    "httpcore",
    "h11",
    "certifi",
    "idna",
    "cryptography",
    "cffi",
    "pycparser",
    "_cffi_backend",
    "packaging",
    "yaml",
    "_yaml",
    "pyyaml",
    "numpy",
    "loguru",
    "fasteners",
    "segno",
    "keyring",
    "openpyxl",
    "lark",
})


def _trim_host_shared_vendor_deps(vendor_target: Path) -> None:
    """剔除宿主已内置的公共依赖及其 dist-info，仅保留插件增量依赖。"""
    host_dists = {
        name.replace("-", "_")
        for name in collect_runtime_host_distributions(ROOT / "pyproject.toml")
    }
    shared_stems = HOST_SHARED_VENDOR_TOPLEVEL | host_dists
    for entry in list(vendor_target.iterdir()):
        name_lower = entry.name.lower()
        stem = name_lower.split(".", 1)[0].split("-", 1)[0].replace("-", "_")
        if (
            stem in shared_stems
            or name_lower in HOST_SHARED_VENDOR_TOPLEVEL
            or name_lower.replace("-", "_") in shared_stems
        ):
            if entry.is_dir():
                shutil.rmtree(entry)
            else:
                entry.unlink(missing_ok=True)


def _install_vendor_deps(
    requirements_file: Path,
    vendor_target: Path,
    *,
    uv_bin: str = "uv",
    trim_host_deps: bool = True,
) -> None:
    """用 ``uv pip install --target`` 安装插件自带依赖（供含原生/独立依赖插件使用）。"""
    vendor_target.mkdir(parents=True, exist_ok=True)
    cmd = [
        uv_bin,
        "pip",
        "install",
        "--target",
        str(vendor_target),
        "-r",
        str(requirements_file),
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
    if proc.returncode != 0:
        raise RuntimeError(f"安装插件依赖失败:\n{proc.stdout}\n{proc.stderr}")
    if trim_host_deps:
        _trim_host_shared_vendor_deps(vendor_target)

def build_single_plugin(
    plugin_dir: Path,
    output_dir: Path,
    *,
    abi_override: str = "",
    install_vendor: bool = True,
) -> dict[str, Any]:
    """构建单个插件目录，返回构建元数据并写入 ``.zip`` 与 ``.meta.json``。"""
    manifest_path = plugin_dir / MANIFEST_FILENAME
    if not manifest_path.is_file():
        raise FileNotFoundError(f"插件目录缺少 {MANIFEST_FILENAME}: {plugin_dir}")

    manifest_text = manifest_path.read_text(encoding="utf-8")
    manifest = parse_manifest_toml(manifest_text, root_path=plugin_dir, source="external_dir")
    if manifest.id != plugin_dir.name:
        raise ValueError(f"插件目录名 {plugin_dir.name!r} 与清单 id {manifest.id!r} 不一致")

    req_file = plugin_dir / "requirements.txt"
    has_vendor = bool(manifest.vendor_dir and req_file.is_file())
    if abi_override:
        resolved_abi = abi_override
    elif has_vendor and manifest.abi in {"", "py3-none-any", "auto"}:
        resolved_abi = current_platform_abi()
    else:
        resolved_abi = manifest.abi or "py3-none-any"

    output_dir.mkdir(parents=True, exist_ok=True)
    stem = f"{manifest.id}-{manifest.version}-{resolved_abi}"
    archive_path = output_dir / f"{stem}.zip"
    meta_path = output_dir / f"{stem}.meta.json"

    with tempfile.TemporaryDirectory(prefix=f"lvj-plugin-{manifest.id}-") as tmp:
        tmp_root = Path(tmp)
        vendor_staging: Path | None = None
        if has_vendor and install_vendor and manifest.vendor_dir:
            vendor_staging = tmp_root / manifest.vendor_dir
            _install_vendor_deps(req_file, vendor_staging)

        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as bundle:
            for path in sorted(plugin_dir.rglob("*"), key=lambda item: item.as_posix()):
                if not path.is_file():
                    continue
                relative = path.relative_to(plugin_dir)
                if EXCLUDED_PARTS.intersection(relative.parts):
                    continue
                if path.suffix in EXCLUDED_SUFFIXES:
                    continue
                if manifest.vendor_dir and relative.parts[0] == manifest.vendor_dir:
                    continue
                bundle.write(path, f"{manifest.id}/{relative.as_posix()}")

            if vendor_staging is not None and vendor_staging.is_dir() and manifest.vendor_dir:
                for path in sorted(vendor_staging.rglob("*"), key=lambda item: item.as_posix()):
                    if not path.is_file():
                        continue
                    relative = path.relative_to(vendor_staging)
                    if EXCLUDED_PARTS.intersection(relative.parts):
                        continue
                    if path.suffix in EXCLUDED_SUFFIXES:
                        continue
                    bundle.write(path, f"{manifest.id}/{manifest.vendor_dir}/{relative.as_posix()}")

        raw_zip = buf.getvalue()

    validate_plugin_archive(raw_zip, expected_plugin_id=manifest.id)
    archive_path.write_bytes(raw_zip)

    meta: dict[str, Any] = {
        "id": manifest.id,
        "name": manifest.name,
        "summary": manifest.summary,
        "version": manifest.version,
        "plugin_api": manifest.plugin_api,
        "min_host_version": manifest.min_host_version,
        "max_host_version_exclusive": manifest.max_host_version_exclusive,
        "tier": manifest.tier,
        "required_features": list(manifest.required_features),
        "requires": list(manifest.requires),
        "environments": list(manifest.environments),
        "abi": resolved_abi,
        "vendor_dir": manifest.vendor_dir or "",
        "archive": archive_path.name,
        "sha256": digest(raw_zip),
        "size_bytes": len(raw_zip),
    }
    meta_path.write_text(json.dumps(meta, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return meta


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="构建指定外置插件分发包与元数据")
    parser.add_argument("--plugins-dir", type=Path, default=ROOT / "plugins", help="插件源码根目录")
    parser.add_argument("--output", type=Path, default=ROOT / "dist" / "plugins", help="产物输出目录")
    parser.add_argument("--plugin", action="append", dest="plugins", default=[], help="指定插件 id（可重复）")
    parser.add_argument("--all", action="store_true", help="构建目录下全部带 plugin.toml 的插件")
    parser.add_argument("--abi", default="", help="覆盖 ABI 标识（默认按插件清单或当前平台推导）")
    parser.add_argument("--skip-vendor", action="store_true", help="跳过 requirements.txt 依赖安装")
    parser.add_argument("--json", action="store_true", dest="as_json", help="以 JSON 数组输出构建结果")
    args = parser.parse_args(argv)

    available = discover_plugin_dirs(args.plugins_dir)
    if args.all:
        targets = list(available.keys())
    else:
        targets = list(dict.fromkeys(args.plugins))

    if not targets:
        print("请指定 --plugin <id> 或 --all", file=sys.stderr)
        return 2

    missing = [pid for pid in targets if pid not in available]
    if missing:
        print(f"找不到插件目录或缺少 plugin.toml: {', '.join(missing)}", file=sys.stderr)
        return 2

    results: list[dict[str, Any]] = []
    for pid in targets:
        meta = build_single_plugin(
            available[pid],
            args.output,
            abi_override=args.abi,
            install_vendor=not args.skip_vendor,
        )
        results.append(meta)
        if not args.as_json:
            print(
                f"[build] {meta['id']} v{meta['version']} ({meta['tier']}, {meta['abi']}) "
                f"-> {args.output / meta['archive']} ({meta['size_bytes']} bytes)"
            )

    if args.as_json:
        print(json.dumps(results, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
