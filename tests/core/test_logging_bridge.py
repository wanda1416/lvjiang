"""标准库 logging -> loguru 转发桥接测试。"""
from __future__ import annotations

import logging

from loguru import logger

from lvjiang.__main__ import _InterceptHandler


def test_intercept_handler_downgrades_httpx_info_to_debug() -> None:
    """httpx 的 INFO 请求日志应降级为 DEBUG；WARNING 及其他库 INFO 保持原级别。"""
    captured: list[tuple[str, str, str]] = []
    sink_id = logger.add(
        lambda msg: captured.append(
            (msg.record["level"].name, msg.record["name"], msg.record["message"])
        ),
        level="DEBUG",
    )
    handler = _InterceptHandler()
    try:
        handler.emit(
            logging.LogRecord(
                name="httpx",
                level=logging.INFO,
                pathname=__file__,
                lineno=10,
                msg='HTTP Request: POST https://example.com/api "HTTP/1.1 200 OK"',
                args=(),
                exc_info=None,
            )
        )
        handler.emit(
            logging.LogRecord(
                name="httpx",
                level=logging.WARNING,
                pathname=__file__,
                lineno=11,
                msg="httpx warning",
                args=(),
                exc_info=None,
            )
        )
        handler.emit(
            logging.LogRecord(
                name="other_lib",
                level=logging.INFO,
                pathname=__file__,
                lineno=12,
                msg="other info",
                args=(),
                exc_info=None,
            )
        )
    finally:
        logger.remove(sink_id)

    assert captured == [
        ("DEBUG", "httpx", 'HTTP Request: POST https://example.com/api "HTTP/1.1 200 OK"'),
        ("WARNING", "httpx", "httpx warning"),
        ("INFO", "other_lib", "other info"),
    ]
