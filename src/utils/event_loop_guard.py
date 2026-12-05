"""看护 asyncio 事件循环，修复或终止 self-pipe 损坏的 MCP 进程。

背景（真实故障）：
    Windows 的 ``ProactorEventLoop`` 依赖一个内部 self-pipe（socketpair）
    来唤醒循环。进程长时间空闲、休眠唤醒或 RDP 会话切换后，读取 self-pipe
    可能失败：

        asyncio - ERROR - Error on reading from the event loop self pipe
        OSError: [WinError 121] 信号灯超时时间已到

    asyncio 捕获该异常后只会调用一次异常处理器，**不会重建 self-pipe，也不会
    重新挂起读取**。事件循环仍在 `running=True`，但 `call_soon_threadsafe`
    的唤醒信号再也无法送达；等待 I/O 的主协程会永久挂在 Future 上。进程活着、
    stdio 连接也还在，却再也不处理任何请求，MCP 客户端只能无限等待。

恢复策略：
    1. 重建 self-pipe 并重新挂起读取（参考 CPython gh-156333 的修复思路），
       进程无需重启，MCP 会话也不会断开；
    2. 若重建失败，或在短时间内反复损坏，则立即退出进程，交给 MCP 客户端
       重新拉起新实例；
    3. 任何情况下都不允许进程处于「不响应请求、也不退出」的僵尸状态。
"""

from __future__ import annotations

import asyncio
import logging
import os
import sys
import time
from collections import deque
from typing import Any, Callable, Optional

logger = logging.getLogger(__name__)

# asyncio 源码中的固定英文消息，不受系统语言影响。
EVENT_LOOP_SELF_PIPE_MESSAGE = "Error on reading from the event loop self pipe"

# WinError 121 = ERROR_SEM_TIMEOUT（信号灯超时时间已到）
_WINERROR_SEM_TIMEOUT = 121

# 短时间内反复损坏说明修复不可靠，直接退出让客户端重启。
DEFAULT_MAX_REPAIRS = 3
DEFAULT_REPAIR_WINDOW_SECONDS = 60.0

_GUARD_ATTR = "_daofy_self_pipe_guard"


def is_event_loop_self_pipe_error(context: dict[str, Any]) -> bool:
    """判断 asyncio 异常上下文是否表示 self-pipe 已损坏。

    Args:
        context: asyncio 传给异常处理器的上下文字典，通常包含
            ``message``、``exception``、``loop``。

    Returns:
        当异常来自事件循环 self-pipe 读取失败时返回 True。
    """
    if not isinstance(context, dict):
        return False

    message = str(context.get("message") or "")
    if EVENT_LOOP_SELF_PIPE_MESSAGE in message:
        return True

    # 兜底：某些 SDK/回调会把 WinError 121 包成别的消息。121 也可能是普通
    # 工具 I/O 的错误，因此只有消息明确指向 self-pipe 时才判定为致命。
    exc = context.get("exception")
    if (
        isinstance(exc, OSError)
        and getattr(exc, "winerror", None) == _WINERROR_SEM_TIMEOUT
        and "self pipe" in message.lower()
    ):
        return True

    return False


def _safe_close(sock: Any) -> None:
    """关闭 socket，忽略重复关闭等报错。"""
    if sock is None:
        return
    try:
        sock.close()
    except OSError:
        pass


def _repair_proactor_self_pipe(loop: Any) -> None:
    """为 Proactor 事件循环重建 self-pipe 并重新挂起读取。

    只使用 CPython 3.8+ 一直稳定的私有属性（``_proactor``、``_ssock``、
    ``_csock``、``_self_reading_future``、``_loop_self_reading``）。若未来
    版本改动导致属性缺失，这里会抛异常，由调用方降级为退出进程。

    Args:
        loop: 正在运行的 Proactor 事件循环。

    Raises:
        RuntimeError: 当前循环不是可修复的 Proactor 循环。
        OSError: 创建新 socketpair 失败。
    """
    # 延迟导入：本模块在 server 启动早期被导入，避免额外依赖。
    import signal
    import socket
    import threading

    proactor = getattr(loop, "_proactor", None)
    if proactor is None or not callable(getattr(proactor, "recv", None)):
        raise RuntimeError("event loop has no proactor to repair")

    old_ssock = getattr(loop, "_ssock", None)
    old_csock = getattr(loop, "_csock", None)
    if old_ssock is None or old_csock is None:
        raise RuntimeError("event loop self-pipe already closed")

    new_ssock, new_csock = socket.socketpair()
    try:
        new_ssock.setblocking(False)
        new_csock.setblocking(False)

        # 信号唤醒 fd 指向旧 socket，必须换成新的。非主线程无法设置，
        # 但请求投递走 _write_to_self，不依赖信号唤醒，因此失败不致命。
        if threading.current_thread() is threading.main_thread():
            try:
                signal.set_wakeup_fd(new_csock.fileno())
            except (ValueError, OSError):
                logger.warning(
                    "mcp_lifecycle event=self_pipe_repair_warning "
                    "reason=set_wakeup_fd_failed",
                )

        pending = getattr(loop, "_self_reading_future", None)
        if pending is not None and not pending.done():
            try:
                pending.cancel()
            except Exception:  # noqa: BLE001 - 取消失败不影响重建
                pass

        # 先替换再关旧 socket：期间其他线程的 _write_to_self 会写新 socket。
        loop._ssock = new_ssock
        loop._csock = new_csock
        loop._self_reading_future = None
    except BaseException:
        _safe_close(new_ssock)
        _safe_close(new_csock)
        raise

    _safe_close(old_ssock)
    _safe_close(old_csock)

    # 关键：异常处理器运行在 _run_once 的回调阶段，此处 call_soon 会让下一轮
    # _run_once 的 _ready 非空 → timeout=0 → 立即重新挂起 self-pipe 读取。
    loop.call_soon(loop._loop_self_reading)


def _flush_logs_best_effort() -> None:
    """在强制退出前尽力刷盘，不抛异常、不依赖日志系统状态。"""
    for handler in logging.getLogger().handlers:
        try:
            handler.flush()
        except Exception:
            pass
    for stream in (sys.stderr, sys.stdout):
        try:
            stream.flush()
        except Exception:
            pass


def install_event_loop_guard(
    loop: Optional[asyncio.AbstractEventLoop] = None,
    *,
    exit_func: Callable[[int], Any] = os._exit,
    exit_code: int = 1,
    repair: bool = True,
    max_repairs: int = DEFAULT_MAX_REPAIRS,
    repair_window_seconds: float = DEFAULT_REPAIR_WINDOW_SECONDS,
    clock: Callable[[], float] = time.monotonic,
) -> bool:
    """为事件循环安装 self-pipe 致命错误看护。

    捕获到 self-pipe 错误后先尝试重建 self-pipe；重建失败或短时间反复损坏时，
    记录 ``event_loop_fatal`` 日志并调用 ``exit_func``（默认 ``os._exit``）
    立即退出，避免僵尸连接。

    Args:
        loop: 目标事件循环，默认取当前正在运行的循环。
        exit_func: 退出函数，默认 ``os._exit``；测试可注入替身。
        exit_code: 退出码，默认 1。
        repair: 是否先尝试原地重建 self-pipe，默认 True。
        max_repairs: ``repair_window_seconds`` 内允许的最大修复次数。
        repair_window_seconds: 修复次数统计窗口（秒）。
        clock: 单调时钟，测试可注入替身。

    Returns:
        首次安装返回 True，重复安装返回 False（不重复包装处理器）。

    Raises:
        RuntimeError: 未传 ``loop`` 且当前没有正在运行的事件循环。
    """
    if loop is None:
        loop = asyncio.get_running_loop()

    if getattr(loop, _GUARD_ATTR, False):
        return False

    previous_handler = loop.get_exception_handler()
    repair_times: deque[float] = deque()

    def _hard_exit(reason: str, context: dict[str, Any], **extra: Any) -> None:
        exc = context.get("exception")
        exc_info = (
            (type(exc), exc, exc.__traceback__)
            if isinstance(exc, BaseException)
            else None
        )
        try:
            logger.critical(
                "mcp_lifecycle event=event_loop_fatal reason=%s "
                "action=hard_exit exit_code=%d %s",
                reason,
                exit_code,
                " ".join(f"{key}={value}" for key, value in extra.items()),
                exc_info=exc_info,
            )
        except Exception:
            # 日志失败也必须退出，否则进程仍旧僵死。
            pass
        finally:
            _flush_logs_best_effort()
            exit_func(exit_code)

    def _handle_exception(
        current_loop: asyncio.AbstractEventLoop,
        context: dict[str, Any],
    ) -> None:
        if not is_event_loop_self_pipe_error(context):
            if previous_handler is not None:
                previous_handler(current_loop, context)
            else:
                current_loop.default_exception_handler(context)
            return

        if not repair:
            _hard_exit("self_pipe_broken", context)
            return

        now = clock()
        while repair_times and now - repair_times[0] > repair_window_seconds:
            repair_times.popleft()
        if len(repair_times) >= max_repairs:
            _hard_exit(
                "self_pipe_unstable",
                context,
                repairs=len(repair_times),
                window_s=repair_window_seconds,
            )
            return

        try:
            _repair_proactor_self_pipe(current_loop)
        except Exception as exc:  # noqa: BLE001 - 任何修复失败都降级为退出
            _hard_exit(
                "self_pipe_repair_failed",
                context,
                error=type(exc).__name__,
            )
            return

        repair_times.append(now)
        logger.warning(
            "mcp_lifecycle event=self_pipe_repaired reason=self_pipe_broken "
            "action=rebuild_self_pipe attempt=%d/%d",
            len(repair_times),
            max_repairs,
        )

    loop.set_exception_handler(_handle_exception)
    setattr(loop, _GUARD_ATTR, True)
    return True
