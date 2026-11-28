"""官方 system 预置包：标准库构建、校验、整目录升级；不访问个人配置。"""
from __future__ import annotations

import hashlib
import json
import shutil
import tempfile
import time
import zipfile
from collections.abc import Callable, Collection
from pathlib import Path, PurePosixPath

from ..._version import __version__
from ..fs_util import atomic_write_bytes
from ..json_files import formatted_json, formatted_json_bytes
from .bundle import (
    json_bytes,
    read_tree,
    series,
    tree_digest,
    validate_names,
)
from .preset_sources import normalize_tree

PRESET_FORMAT = 2
MAX_PRESET_BYTES = 256 << 20
#: 预置包必备的基础定义；布局清单已目录化（layouts/{key}.yaml），
#: 这里只点名安卓默认布局作存在性锚点，完整清单仍以包内容为准。
_PRESET_BASE_FILES = ("app.yaml", "ocr.yaml", "layouts/android.yaml")


def _has_base_files(files: Collection[str]) -> bool:
    return set(_PRESET_BASE_FILES) <= set(files)


#: Windows 上目录改名被瞬时占用时给出的错误码：5 拒绝访问、32 共享冲突。
_BUSY_RENAME_WINERRORS = frozenset({5, 32})
_BUSY_RENAME_ATTEMPTS = 3
_BUSY_RENAME_DELAY = 0.05


def _is_transient_rename_error(exc: OSError) -> bool:
    """是否是「目录正被别人短暂拿着」这类可重试的改名失败。"""
    return isinstance(exc, PermissionError) or getattr(
        exc, "winerror", None) in _BUSY_RENAME_WINERRORS


def _rename_directory(source: Path, target: Path) -> None:
    """整目录改名；被瞬时占用时有界重试，耗尽后抛原异常。

    首次启动或升级装预置时，``config/system`` 只要被杀软扫描、索引器或另一个
    进程短暂持有，Windows 的目录改名就直接拒绝访问，用户看到的是「预置配置
    初始化失败」而起不来。这类占用是毫秒级的，重试两三次即可；真正的错误
    （跨卷、只读、目标被占成文件）重试也不会成功，所以不做更多兜底、也不吞异常。
    """
    for attempt in range(1, _BUSY_RENAME_ATTEMPTS + 1):
        try:
            source.rename(target)
            return
        except OSError as exc:
            if attempt >= _BUSY_RENAME_ATTEMPTS or not _is_transient_rename_error(exc):
                raise
            time.sleep(_BUSY_RENAME_DELAY)


def build_system_preset(system_dir: Path, destination: Path, *,
                        include: Collection[str] | None = None) -> dict:
    """输入仅为官方 system 根；文件顺序和 ZIP 时间固定，便于复核内容摘要。

    ``include`` 给定时只读取其中的相对路径。构建脚本用它排除工作区里
    未纳入 git 的草稿（编辑器临时脚本等），使同一个提交在任何机器上
    得到相同摘要；传入但磁盘上缺失的路径视为错误。

    文本文件的行尾统一归一为 LF：工作区被外部工具写成 CRLF 时，``.gitattributes``
    让它在 git 状态里隐身，按磁盘字节打包却会让摘要漂移。
    """
    contents = read_tree(system_dir, only=include)
    if include is not None:
        missing = sorted(set(include) - contents.keys())
        if missing:
            raise ValueError(f"官方预置缺少文件: {missing[0]}")
    contents = normalize_tree(contents)
    files = {name: hashlib.sha256(data).hexdigest() for name, data in contents.items()}
    if not _has_base_files(files.keys()):
        raise ValueError("官方预置包缺少应用、OCR 或布局定义")
    if sum(map(len, contents.values())) > MAX_PRESET_BYTES:
        raise ValueError("官方预置包展开后超过限制")
    preset_id = tree_digest(contents)
    manifest = {"format": PRESET_FORMAT, "app_version": __version__, "preset_id": preset_id, "files": files}
    destination.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(destination, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        payload = {f"system/{name}": data for name, data in contents.items()}
        for name, data in {**payload, "manifest.json": formatted_json_bytes(manifest)}.items():
            info = zipfile.ZipInfo(name, (1980, 1, 1, 0, 0, 0))
            info.compress_type = zipfile.ZIP_DEFLATED
            archive.writestr(info, data)
    return manifest


def install_system_preset(archive_path: Path, root: Path, *, on_applied: Callable[[], None] | None = None) -> bool:
    """只交换 system；按预置内容摘要去重，PC 同步后重启不反向覆盖。"""
    from ..paths import config_directory, get_config_system_dir, session_directory
    config = config_directory(root)
    config.mkdir(parents=True, exist_ok=True)
    marker = session_directory(config) / "preset.json"
    target = get_config_system_dir(config)
    with zipfile.ZipFile(archive_path) as archive:
        manifest = json.loads(archive.read("manifest.json"))
        files = manifest["files"]
        validate_names(files)
        if manifest.get("format") != PRESET_FORMAT or manifest.get("app_version") != __version__:
            raise ValueError("预置包格式或应用版本不一致")
        digest = hashlib.sha256(json_bytes(files)).hexdigest()
        if digest != manifest.get("preset_id"):
            raise ValueError("预置清单摘要不一致")
        if marker.exists() and all(
                (target / name).is_file() for name in _PRESET_BASE_FILES):
            saved = json.loads(marker.read_text(encoding="utf-8"))
            if saved.get("preset_id") == digest:
                return False
        names = archive.namelist()
        if len(names) != len(set(names)) or set(names) != {*(f"system/{name}" for name in files), "manifest.json"}:
            raise ValueError("预置包文件清单不一致")
        if sum(info.file_size for info in archive.infolist()) > MAX_PRESET_BYTES:
            raise ValueError("预置包展开后超过限制")
        if not _has_base_files(files.keys()):
            raise ValueError("预置包缺少基础定义")
        with tempfile.TemporaryDirectory(prefix=".preset-stage-", dir=config) as temporary:
            stage = Path(temporary)
            new = stage / "new"
            new.mkdir()
            for name, expected in files.items():
                rel = PurePosixPath(name)
                if rel.is_absolute() or ".." in rel.parts or "\\" in name or rel.as_posix() != name:
                    raise ValueError("预置包包含非法路径")
                data = archive.read(f"system/{name}")
                if hashlib.sha256(data).hexdigest() != expected:
                    raise ValueError("预置文件校验失败")
                path = new.joinpath(*rel.parts)
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(data)
            old = stage / "old"
            from ..paths import session_directory
            identity = session_directory(config) / "baseline.json"
            old_identity = identity.read_bytes() if identity.exists() else None
            if target.exists():
                _rename_directory(target, old)
            try:
                _rename_directory(new, target)
                if on_applied:
                    on_applied()
                write_baseline_identity(target, __version__, config_dir=config)
                # 不再调用 UpdateStore.baseline()：手机无在线配置，r0 校验没有
                # 消费者，却会在「同版本内预置内容变化」时拿旧 r0 比对新摘要，
                # 把正常升级误判成「无法确认原始预置基底」并打断启动。
                marker.parent.mkdir(parents=True, exist_ok=True)
                # 只记录最后安装的官方代次，不代表当前 system 来自 PC 还是 APK。
                pending = stage / "preset.json"
                # 标记文件也在配置目录里，行尾固定 LF，与其它配置落盘保持一致。
                pending.write_text(
                    formatted_json({"preset_id": digest, "app_version": __version__}),
                    encoding="utf-8", newline="\n")
                pending.replace(marker)
            except Exception:
                if old_identity is None:
                    identity.unlink(missing_ok=True)
                else:
                    atomic_write_bytes(identity, old_identity, prefix=".baseline-")
                if target.exists():
                    _rename_directory(target, stage / "failed")
                if old.exists():
                    _rename_directory(old, target)
                raise
            if old.exists():
                backup = root / "preset-backup/system"
                backup.parent.mkdir(parents=True, exist_ok=True)
                if backup.exists():
                    shutil.rmtree(backup)
                _rename_directory(old, backup)
    return True


def write_baseline_identity(system_dir: Path, app_version: str, *, config_dir: Path | None = None) -> dict:
    """只用于可信打包/预置安装，不从已在线更新的用户 system 推导 r0。"""
    files = read_tree(system_dir)
    version = series(app_version)
    identity = {"app_series": version, "sha256": tree_digest(files)}
    from ..paths import session_directory
    atomic_write_bytes(session_directory(config_dir) / "baseline.json", formatted_json_bytes(identity), prefix=".baseline-", fsync=True)
    return identity
