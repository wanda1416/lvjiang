"""插件压缩包（``plugins/<name>.zip``）的展开。

外置插件有两种等价形态：目录 ``plugins/<name>/`` 与压缩包
``plugins/<name>.zip``。压缩包在导入前展开成压缩包旁的同名目录，之后与手工放的
目录插件走同一条挂载与导入路径 —— 插件里的 ``__file__``、自带 i18n 目录与普通
文件读取因此不需要任何特殊处理，安装目录里最终看到的也是普通的插件目录。

展开目录里带一个来源标记（``.from-archive``，内容是压缩包摘要）：摘要一致就复用，
压缩包换过就重新展开；没有标记的同名目录是用户自己放的，目录优先，压缩包不覆盖它。
"""
from __future__ import annotations

import hashlib
import secrets
import shutil
import zipfile
from pathlib import Path

#: 展开目录里的来源标记；没有它说明目录是手工放的。
SOURCE_MARKER = ".from-archive"


def _make_staging_dir(parent: Path, prefix: str) -> Path:
    """创建继承父目录默认 ACL 的暂存目录，避免 Windows 上 mkdtemp 剥离继承权限。"""
    for _ in range(32):
        candidate = parent / f"{prefix}{secrets.token_hex(6)}"
        try:
            candidate.mkdir(mode=0o777, exist_ok=False)
            return candidate
        except FileExistsError:
            continue
    raise OSError(f"无法在 {parent} 创建暂存目录")


def materialize(name: str, archive: Path, *, root: Path) -> Path:
    """把 ``root/<name>.zip`` 展开成 ``root/<name>/`` 并返回插件目录。"""
    target = root / name
    digest = _digest(archive)
    if target.is_dir():
        marker = _read_marker(target)
        if marker is None or marker == digest:
            # 没有标记：手工放的目录优先，压缩包不覆盖；标记一致：已经展开过。
            return target

    staging = _make_staging_dir(root, f".{name}-")
    try:
        if target.is_dir():
            # 压缩包换过：丢掉旧内容重新展开。
            shutil.rmtree(target)
        with zipfile.ZipFile(archive) as bundle:
            bundle.extractall(staging)
        package = _package_directory(staging)
        if package is None:
            raise ValueError(
                f"压缩包里找不到插件包：需要在包内保留 {name}/__init__.py"
                "（把插件目录本身压成 zip）"
            )
        # 标记先写进包内再改名，并发的另一实例看到的目录就是完整的。
        (package / SOURCE_MARKER).write_text(f"{digest}\n", encoding="utf-8", newline="\n")
        _install(package, target, digest)
    except (zipfile.BadZipFile, RuntimeError, OSError) as error:
        raise ValueError(f"插件压缩包无法展开: {error}") from error
    finally:
        shutil.rmtree(staging, ignore_errors=True)
    return target


def _package_directory(directory: Path) -> Path | None:
    """插件包根：目录本身或唯一的顶层子目录，两者都必须带 ``__init__.py``。"""
    if not directory.is_dir():
        return None
    if (directory / "__init__.py").is_file():
        return directory
    candidates = [
        entry for entry in directory.iterdir()
        if entry.is_dir() and (entry / "__init__.py").is_file()
    ]
    return candidates[0] if len(candidates) == 1 else None


def _install(package: Path, target: Path, digest: str) -> None:
    """把包根搬到插件目录；并发展开同一份内容时认先到的那一份。"""
    try:
        package.rename(target)
    except OSError:
        # Windows 给 FileExistsError，POSIX 给 ENOTEMPTY：目标已是同一份内容即可。
        if _read_marker(target) != digest:
            raise


def _read_marker(directory: Path) -> str | None:
    """展开目录的来源摘要；目录不是本模块展开的（或不可读）时返回 None。"""
    try:
        return (directory / SOURCE_MARKER).read_text(encoding="utf-8").strip()
    except OSError:
        return None


def _digest(archive: Path) -> str:
    """压缩包内容摘要，用于判断展开目录是否还对应当前压缩包。"""
    digest = hashlib.sha256()
    with archive.open("rb") as stream:
        for chunk in iter(lambda: stream.read(1 << 20), b""):
            digest.update(chunk)
    return digest.hexdigest()[:16]
