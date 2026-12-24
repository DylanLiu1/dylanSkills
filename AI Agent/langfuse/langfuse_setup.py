"""Langfuse SDK 初始化与生命周期（Python agent 侧）。

依赖: pip install "langfuse>=5,<6"   # 自托管需 Langfuse v4 >= v4.59.0
环境变量: LANGFUSE_PUBLIC_KEY / LANGFUSE_SECRET_KEY / LANGFUSE_BASE_URL

参考: docs/langfuse-observability-design.md §2.2
"""

from __future__ import annotations

import logging

log = logging.getLogger(__name__)


def setup_langfuse(enabled: bool = True):
    """进程启动时调用一次。SDK 是单例，自动读环境变量并初始化 OpenTelemetry。"""
    if not enabled:
        log.info("langfuse.disabled")
        return None
    from langfuse import get_client

    client = get_client()
    if not client.auth_check():
        raise RuntimeError(
            "Langfuse auth_check failed: check keys and LANGFUSE_BASE_URL "
            "(self-hosted v4 >= v4.59.0 for Python SDK v5)"
        )
    log.info("langfuse.ready")
    return client


async def shutdown_langfuse(client) -> None:
    """优雅停机时刷出后台批次；短脚本在 finally 里直接调 client.flush()。"""
    if client is None:
        return
    try:
        client.flush()
        log.info("langfuse.flushed")
    except Exception:  # SDK 错误不得阻塞停机，也不得影响业务
        log.exception("langfuse.flush_failed")


# FastAPI main.py 中的用法：
#
# @asynccontextmanager
# async def lifespan(app: FastAPI):
#     app.state.langfuse = setup_langfuse(CFG.langfuse_enabled)
#     yield
#     await shutdown_langfuse(app.state.langfuse)
