"""Tests for the asyncio self-pipe guard (repair + hard-exit fallback)."""

import asyncio
import logging
import signal
import socket
import sys
import threading
import time
from typing import Any, Callable

import pytest

from src.utils.event_loop_guard import (
    EVENT_LOOP_SELF_PIPE_MESSAGE,
    install_event_loop_guard,
    is_event_loop_self_pipe_error,
)


def _fatal_context(exception: BaseException | None = None) -> dict[str, Any]:
    return {
        "message": EVENT_LOOP_SELF_PIPE_MESSAGE,
        "exception": exception or OSError("signal lamp timeout"),
    }


class _FakeFuture:
    def __init__(self) -> None:
        self._done = False

    def done(self) -> bool:
        return self._done

    def cancel(self) -> None:
        self._done = True


class _FakeSocket:
    def __init__(self, name: str) -> None:
        self.name = name
        self.closed = False
        self.blocking = True

    def setblocking(self, flag: bool) -> None:
        self.blocking = flag

    def fileno(self) -> int:
        return 4242

    def close(self) -> None:
        self.closed = True


class _FakeProactor:
    def recv(self, sock: Any, size: int) -> _FakeFuture:
        return _FakeFuture()


class _FakeLoop:
    """Minimal stand-in for asyncio.ProactorEventLoop."""

    def __init__(self) -> None:
        self._handler: Callable[..., Any] | None = None
        self._proactor = _FakeProactor()
        self._ssock = _FakeSocket("ssock-old")
        self._csock = _FakeSocket("csock-old")
        self._self_reading_future: _FakeFuture | None = None
        self.scheduled: list[Any] = []
        self.default_calls: list[dict[str, Any]] = []

    def get_exception_handler(self) -> Callable[..., Any] | None:
        return self._handler

    def set_exception_handler(self, handler: Callable[..., Any]) -> None:
        self._handler = handler

    def default_exception_handler(self, context: dict[str, Any]) -> None:
        self.default_calls.append(context)

    def call_exception_handler(self, context: dict[str, Any]) -> None:
        assert self._handler is not None
        self._handler(self, context)

    def call_soon(self, callback: Any) -> Any:
        self.scheduled.append(callback)
        return callback

    def _loop_self_reading(self) -> None:
        """Stand-in for the real self-pipe read re-arm callback."""


def _patch_socketpair(
    monkeypatch: Any,
    created: list[tuple[_FakeSocket, _FakeSocket]] | None = None,
) -> None:
    def _factory() -> tuple[_FakeSocket, _FakeSocket]:
        pair = (_FakeSocket("ssock-new"), _FakeSocket("csock-new"))
        if created is not None:
            created.append(pair)
        return pair

    monkeypatch.setattr(socket, "socketpair", _factory)


def _patch_wakeup_fd(monkeypatch: Any) -> list[int]:
    calls: list[int] = []
    monkeypatch.setattr(signal, "set_wakeup_fd", calls.append)
    return calls


def test_matches_asyncio_self_pipe_message() -> None:
    assert is_event_loop_self_pipe_error(_fatal_context())


def test_ignores_unrelated_exception_contexts() -> None:
    assert not is_event_loop_self_pipe_error(
        {"message": "Exception in callback", "exception": RuntimeError("boom")}
    )
    assert not is_event_loop_self_pipe_error({})  # type: ignore[arg-type]


def test_guard_rebuilds_self_pipe_instead_of_exiting(monkeypatch, caplog) -> None:
    loop = _FakeLoop()
    old_ssock, old_csock = loop._ssock, loop._csock
    _patch_socketpair(monkeypatch)
    wakeup_fds = _patch_wakeup_fd(monkeypatch)
    exits: list[int] = []

    caplog.set_level(logging.WARNING, logger="src.utils.event_loop_guard")
    assert install_event_loop_guard(loop, exit_func=exits.append) is True

    loop.call_exception_handler(_fatal_context())

    assert exits == []
    assert loop._ssock is not old_ssock
    assert loop._csock is not old_csock
    assert old_ssock.closed and old_csock.closed
    assert loop._self_reading_future is None
    assert loop.scheduled == [loop._loop_self_reading]
    assert wakeup_fds == [4242]
    assert "event=self_pipe_repaired" in caplog.text
    assert "action=rebuild_self_pipe" in caplog.text


def test_guard_hard_exits_when_repair_fails(monkeypatch, caplog) -> None:
    loop = _FakeLoop()
    _patch_wakeup_fd(monkeypatch)
    exits: list[int] = []

    def _broken_socketpair() -> None:
        raise OSError("socketpair unavailable")

    monkeypatch.setattr(socket, "socketpair", _broken_socketpair)

    caplog.set_level(logging.CRITICAL, logger="src.utils.event_loop_guard")
    assert install_event_loop_guard(loop, exit_func=exits.append) is True

    loop.call_exception_handler(_fatal_context())

    assert exits == [1]
    assert "event=event_loop_fatal" in caplog.text
    assert "reason=self_pipe_repair_failed" in caplog.text
    assert "action=hard_exit" in caplog.text


def test_guard_hard_exits_when_repair_is_disabled(monkeypatch, caplog) -> None:
    loop = _FakeLoop()
    old_ssock = loop._ssock
    exits: list[int] = []

    caplog.set_level(logging.CRITICAL, logger="src.utils.event_loop_guard")
    assert (
        install_event_loop_guard(loop, exit_func=exits.append, repair=False) is True
    )

    loop.call_exception_handler(_fatal_context())

    assert exits == [1]
    assert loop._ssock is old_ssock
    assert "reason=self_pipe_broken" in caplog.text


def test_guard_hard_exits_when_self_pipe_keeps_breaking(monkeypatch, caplog) -> None:
    loop = _FakeLoop()
    created: list[tuple[_FakeSocket, _FakeSocket]] = []
    _patch_socketpair(monkeypatch, created)
    _patch_wakeup_fd(monkeypatch)
    now = [0.0]
    exits: list[int] = []

    caplog.set_level(logging.CRITICAL, logger="src.utils.event_loop_guard")
    assert (
        install_event_loop_guard(
            loop,
            exit_func=exits.append,
            max_repairs=3,
            repair_window_seconds=60.0,
            clock=lambda: now[0],
        )
        is True
    )

    for _ in range(3):
        loop.call_exception_handler(_fatal_context())
        now[0] += 1.0
    assert exits == []
    assert len(created) == 3

    loop.call_exception_handler(_fatal_context())

    assert exits == [1]
    assert "reason=self_pipe_unstable" in caplog.text


def test_guard_resets_repair_budget_after_window(monkeypatch) -> None:
    loop = _FakeLoop()
    created: list[tuple[_FakeSocket, _FakeSocket]] = []
    _patch_socketpair(monkeypatch, created)
    _patch_wakeup_fd(monkeypatch)
    now = [0.0]
    exits: list[int] = []

    assert (
        install_event_loop_guard(
            loop,
            exit_func=exits.append,
            max_repairs=3,
            repair_window_seconds=60.0,
            clock=lambda: now[0],
        )
        is True
    )

    for _ in range(3):
        loop.call_exception_handler(_fatal_context())
        now[0] += 1.0

    # 窗口外的旧记录被清理，不会累计到下一次。
    now[0] = 1000.0
    loop.call_exception_handler(_fatal_context())

    assert exits == []
    assert len(created) == 4


def test_guard_delegates_non_fatal_errors_to_previous_handler(
    monkeypatch,
) -> None:
    loop = _FakeLoop()
    exits: list[int] = []
    previous_calls: list[dict[str, Any]] = []
    loop.set_exception_handler(
        lambda _loop, context: previous_calls.append(context)
    )
    _patch_socketpair(monkeypatch)
    assert install_event_loop_guard(loop, exit_func=exits.append) is True

    context = {"message": "some other callback failed"}
    loop.call_exception_handler(context)

    assert previous_calls == [context]
    assert exits == []
    assert loop.scheduled == []


def test_guard_falls_back_to_default_handler_when_no_previous() -> None:
    loop = _FakeLoop()
    exits: list[int] = []
    assert install_event_loop_guard(loop, exit_func=exits.append) is True

    context = {"message": "some other callback failed"}
    loop.call_exception_handler(context)

    assert loop.default_calls == [context]
    assert exits == []


def test_guard_is_installed_only_once() -> None:
    loop = _FakeLoop()

    def _never_exit(_code: int) -> None:
        raise AssertionError("exit_func must not be called")

    assert install_event_loop_guard(loop, exit_func=_never_exit) is True
    handler = loop.get_exception_handler()
    assert install_event_loop_guard(loop, exit_func=_never_exit) is False
    assert loop.get_exception_handler() is handler


@pytest.mark.skipif(
    sys.platform != "win32", reason="ProactorEventLoop self-pipe is Windows-only"
)
def test_real_proactor_loop_recovers_after_self_pipe_failure() -> None:
    """集成校验：真实 Proactor 循环在 self-pipe 失败后仍能被线程唤醒。"""

    async def scenario() -> None:
        loop = asyncio.get_running_loop()
        assert install_event_loop_guard(loop) is True

        # 等 ProactorEventLoop 在 _run_forever_setup 中挂起 self-pipe 读取。
        for _ in range(10):
            if getattr(loop, "_self_reading_future", None) is not None:
                break
            await asyncio.sleep(0)

        pending = loop._self_reading_future
        assert pending is not None, "self-pipe read was not armed"

        # 精确复刻真实失败：挂起的读取以 WinError 121 结束。
        pending.set_exception(OSError(121, "semaphore timeout"))
        await asyncio.sleep(0)  # done 回调 -> 异常处理器 -> 重建 self-pipe

        assert loop._ssock is not None and loop._csock is not None
        assert loop._self_reading_future is not pending

        event = asyncio.Event()

        def worker() -> None:
            time.sleep(0.1)
            loop.call_soon_threadsafe(event.set)

        threading.Thread(target=worker, daemon=True).start()
        await asyncio.wait_for(event.wait(), 5)
        await asyncio.sleep(0.05)

    asyncio.run(scenario())
