"""通用本地图片与剪贴板图像读取工具。"""

from __future__ import annotations

from collections.abc import Iterable
from pathlib import Path

import cv2
import numpy as np
from PyQt6.QtCore import QUrl
from PyQt6.QtGui import QImage
from PyQt6.QtWidgets import QApplication

from ...i18n import tr

IMAGE_EXTENSIONS: frozenset[str] = frozenset({
    ".png",
    ".jpg",
    ".jpeg",
    ".bmp",
    ".webp",
})

_last_import_dir: str = ""


def image_file_filter() -> str:
    """返回文件选择对话框使用的图片过滤器。"""
    return tr("图片文件 (*.png *.jpg *.jpeg *.bmp *.webp);;所有文件 (*.*)")


def default_image_import_dir() -> str:
    """返回图片导入对话框的默认起始目录。

    优先复用本次会话中上次选择的目录；首次打开时若 ``logs/image`` 存在则默认定位到该目录。
    """
    if _last_import_dir and Path(_last_import_dir).is_dir():
        return _last_import_dir
    logs_image_dir = Path("logs/image")
    if logs_image_dir.is_dir():
        return str(logs_image_dir.resolve())
    return ""


def remember_image_import_dir(path: str | Path) -> None:
    """记住最近一次成功选择图片所在的目录。"""
    global _last_import_dir
    target = Path(path)
    directory = target if target.is_dir() else target.parent
    if directory.is_dir():
        _last_import_dir = str(directory)


def is_supported_image_file(path: str | Path) -> bool:
    """判断给定路径是否为受支持的本地图片文件。"""
    target = Path(path)
    return target.is_file() and target.suffix.lower() in IMAGE_EXTENSIONS


def extract_image_paths_from_urls(urls: Iterable[QUrl]) -> list[str]:
    """从拖拽或剪贴板的 QUrl 列表中提取受支持的本地图片路径（保序去重）。"""
    paths: list[str] = []
    seen: set[str] = set()
    for url in urls:
        if not url.isLocalFile():
            continue
        local_path = url.toLocalFile()
        if not local_path or local_path in seen:
            continue
        if is_supported_image_file(local_path):
            seen.add(local_path)
            paths.append(local_path)
    return paths


def load_bgr_from_file(path: str | Path) -> np.ndarray | None:
    """读取本地图片为 3 通道 BGR ndarray，支持中文路径并丢弃 Alpha 通道。"""
    try:
        data = np.fromfile(str(path), dtype=np.uint8)
    except OSError:
        return None
    if data.size == 0:
        return None
    img = cv2.imdecode(data, cv2.IMREAD_COLOR)
    if img is None or img.size == 0:
        return None
    return img


def qimage_to_bgr(qimg: QImage) -> np.ndarray | None:
    """将 QImage 转换为连续的 3 通道 BGR ndarray（兼容行对齐填充）。"""
    if qimg.isNull():
        return None
    rgb_img = qimg.convertToFormat(QImage.Format.Format_RGB888)
    width = rgb_img.width()
    height = rgb_img.height()
    if width <= 0 or height <= 0:
        return None
    bytes_per_line = rgb_img.bytesPerLine()
    ptr = rgb_img.constBits()
    if ptr is None:
        return None
    ptr.setsize(height * bytes_per_line)
    arr = np.frombuffer(ptr, dtype=np.uint8).reshape((height, bytes_per_line))  # type: ignore[call-overload]
    rgb = arr[:, : width * 3].reshape((height, width, 3))
    return rgb[:, :, ::-1].copy()


def load_bgr_from_clipboard() -> tuple[list[np.ndarray], str | None]:
    """从系统剪贴板读取一张或多张 BGR 图片（同时支持位图与复制的本地图片文件）。"""
    clipboard = QApplication.clipboard()
    if clipboard is None:
        return [], tr("无法访问剪贴板")
    mime = clipboard.mimeData()
    if mime is None:
        return [], tr("剪贴板中没有图片")

    if mime.hasUrls():
        paths = extract_image_paths_from_urls(mime.urls())
        if paths:
            images = [
                img for path in paths if (img := load_bgr_from_file(path)) is not None
            ]
            if images:
                return images, None
            return [], tr("无法读取剪贴板中的图片文件")

    if mime.hasImage():
        bgr = qimage_to_bgr(clipboard.image())
        if bgr is not None:
            return [bgr], None
        return [], tr("无法解析剪贴板中的图片")

    return [], tr("剪贴板中没有图片")
