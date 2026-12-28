"""本地加速档 OCR 缓存封装（P1.3）。

按 (模型/引擎配置指纹, ocr_cleaner 版本指纹, 布局哈希, 裁剪图字节 sha256, cleaning_group)
做内容寻址缓存；任一要素变动自动失效。发版/CI 全量回归默认关闭（真推理）。
"""

from __future__ import annotations

import hashlib
import json
import os
from collections.abc import Callable
from pathlib import Path
from typing import Any

import numpy as np

from ...core.ocr.engine import OCREngine, OCRResult


def _cleaner_fingerprint() -> str:
    """对当前工作树的 cleaner.py 做内容哈希，清洗规则改动自动失效缓存。"""
    from ...core.ocr import cleaner as cleaner_mod

    src = Path(cleaner_mod.__file__).resolve()
    return hashlib.sha256(src.read_bytes()).hexdigest()[:16]


class CachedOCREngine(OCREngine):
    """继承 OCREngine 并仅在 recognize() 处加盘面内容寻址缓存。"""

    def __init__(
        self,
        cache_dir: Path,
        *,
        layout_sha256: str = "",
        on_hit: Callable[[], None] | None = None,
        rapidocr_options: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(rapidocr_options=rapidocr_options)
        self._cache_dir = cache_dir.resolve()
        self._cache_dir.mkdir(parents=True, exist_ok=True)
        self._on_hit = on_hit
        opts_hash = hashlib.sha256(
            json.dumps(rapidocr_options or {}, sort_keys=True, default=str).encode("utf-8")
        ).hexdigest()[:16]
        self._env_salt = f"{opts_hash}:{_cleaner_fingerprint()}:{layout_sha256[:16]}"

    def _cache_key(self, image: np.ndarray, cleaning_group: str | None) -> str:
        h = hashlib.sha256()
        h.update(self._env_salt.encode("utf-8"))
        h.update(b"|")
        h.update(str(cleaning_group or "").encode("utf-8"))
        h.update(b"|")
        h.update(f"{image.shape}:{image.dtype}".encode())
        h.update(b"|")
        h.update(np.ascontiguousarray(image).tobytes())
        return h.hexdigest()

    def recognize(
        self,
        image: np.ndarray,
        cleaning_group: str | None = None,
    ) -> list[OCRResult]:
        key = self._cache_key(image, cleaning_group)
        bucket = self._cache_dir / key[:2]
        entry_path = bucket / f"{key}.json"
        if entry_path.is_file():
            try:
                raw = json.loads(entry_path.read_text(encoding="utf-8"))
                results = [
                    OCRResult(
                        text=str(item["text"]),
                        confidence=float(item["confidence"]),
                        bbox=[(int(p[0]), int(p[1])) for p in item["bbox"]],
                    )
                    for item in raw
                ]
                if self._on_hit is not None:
                    self._on_hit()
                return results
            except Exception:
                pass

        results = super().recognize(image, cleaning_group=cleaning_group)
        try:
            bucket.mkdir(parents=True, exist_ok=True)
            payload = [
                {
                    "text": r.text,
                    "confidence": float(r.confidence),
                    "bbox": [[int(p[0]), int(p[1])] for p in r.bbox],
                }
                for r in results
            ]
            tmp = entry_path.with_suffix(".json.part")
            tmp.write_text(
                json.dumps(payload, ensure_ascii=False),
                encoding="utf-8",
                newline="\n",
            )
            os.replace(tmp, entry_path)
        except OSError:
            pass
        return results
