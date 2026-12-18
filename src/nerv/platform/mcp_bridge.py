"""Sync ↔ async bridge for the MCP SDK, plus liveness supervision for long actions.

A robot action may take tens of seconds. We do not time out on duration; we time out on
silence: progress notifications are signs of life, a fixed hard cap is the safety belt,
and the caller may abort at any watchdog tick.
"""
from __future__ import annotations

import asyncio
import threading
import time
from typing import Awaitable, Callable, Optional, TypeVar

import httpx
from mcp.client.session import ClientSession
from mcp.client.streamable_http import streamable_http_client

from .. import config

_T = TypeVar("_T")
_loop: asyncio.AbstractEventLoop | None = None
_loop_thread: threading.Thread | None = None
_lock = threading.Lock()
_clients: dict[tuple[float, float], httpx.AsyncClient] = {}
_clients_loop: asyncio.AbstractEventLoop | None = None
_POOL_LIMITS = httpx.Limits(max_connections=32, max_keepalive_connections=16, keepalive_expiry=30.0)


class NodeCallError(Exception):
    pass


class LivenessTimeout(NodeCallError):
    pass


class HardCapTimeout(NodeCallError):
    pass


class CallAborted(NodeCallError):
    pass


class Beat:
    def __init__(self) -> None:
        self._last = time.monotonic()

    def touch(self) -> None:
        self._last = time.monotonic()

    def age(self) -> float:
        return time.monotonic() - self._last


def _ensure_loop() -> asyncio.AbstractEventLoop:
    global _loop, _loop_thread
    with _lock:
        if _loop is None or _loop.is_closed():
            loop = asyncio.new_event_loop()
            thread = threading.Thread(target=loop.run_forever, name="nerv-mcp-loop", daemon=True)
            thread.start()
            _loop = loop
            _loop_thread = thread
        return _loop


async def _close_clients(clients: list[httpx.AsyncClient]) -> None:
    for hc in clients:
        try:
            if not hc.is_closed:
                await hc.aclose()
        except Exception:
            pass


def shutdown(timeout: float = 2.0) -> None:
    """Stop the shared MCP client event loop cleanly on Host teardown."""
    global _loop, _loop_thread, _clients_loop
    with _lock:
        loop, thread = _loop, _loop_thread
        _loop, _loop_thread = None, None
        clients = list(_clients.values())
        _clients.clear()
        _clients_loop = None
    if clients and loop is not None and not loop.is_closed() and loop.is_running():
        try:
            fut = asyncio.run_coroutine_threadsafe(_close_clients(clients), loop)
            fut.result(timeout=min(timeout, 1.0))
        except Exception:
            pass
    if loop is not None and not loop.is_closed():
        try:
            loop.call_soon_threadsafe(loop.stop)
        except RuntimeError:
            pass
    if thread is not None and thread.is_alive():
        thread.join(timeout=timeout)
    if loop is not None and not loop.is_closed() and not loop.is_running():
        try:
            loop.close()
        except RuntimeError:
            pass


def run_sync(coro: Awaitable[_T], timeout: float) -> _T:
    fut = asyncio.run_coroutine_threadsafe(coro, _ensure_loop())
    try:
        return fut.result(timeout=timeout)
    except Exception:
        fut.cancel()
        raise


def run_alive(coro: Awaitable[_T], *, beat: Beat, liveness_s: float, hard_cap_s: float,
              should_abort: Optional[Callable[[], bool]] = None) -> _T:
    async def _supervise() -> _T:
        task = asyncio.ensure_future(coro)
        start = time.monotonic()
        try:
            while True:
                done, _ = await asyncio.wait({task}, timeout=config.BRIDGE_WATCHDOG_POLL_S)
                if done:
                    return task.result()
                if should_abort is not None and should_abort():
                    raise CallAborted("the caller gave up waiting")
                if beat.age() > liveness_s:
                    raise LivenessTimeout(f"no sign of life for {liveness_s:g}s")
                if time.monotonic() - start > hard_cap_s:
                    raise HardCapTimeout(f"exceeded the overall cap of {hard_cap_s:g}s")
        finally:
            if not task.done():
                task.cancel()

    fut = asyncio.run_coroutine_threadsafe(_supervise(), _ensure_loop())
    try:
        return fut.result(timeout=hard_cap_s + config.BRIDGE_GRACE_S)
    except Exception:
        fut.cancel()
        raise


def _get_pooled_client(timeout: float, read_timeout: float | None) -> httpx.AsyncClient | None:
    global _clients_loop
    eff_read = float(read_timeout if read_timeout is not None else timeout)
    key = (float(timeout), eff_read)
    running_loop = asyncio.get_running_loop()
    with _lock:
        if _loop is None or _loop.is_closed() or running_loop is not _loop:
            return None
        if _clients_loop is not running_loop:
            _clients.clear()
            _clients_loop = running_loop
        hc = _clients.get(key)
        if hc is None or hc.is_closed:
            hc = httpx.AsyncClient(
                timeout=httpx.Timeout(key[0], read=key[1]),
                follow_redirects=True,
                limits=_POOL_LIMITS,
                trust_env=False,
            )
            _clients[key] = hc
        return hc


async def with_session(mcp_url: str, op: Callable[[ClientSession], Awaitable[_T]], timeout: float,
                       read_timeout: float | None = None) -> _T:
    pooled = _get_pooled_client(timeout, read_timeout)
    if pooled is not None:
        async with streamable_http_client(mcp_url, http_client=pooled) as (reader, writer, _):
            async with ClientSession(reader, writer) as session:
                await session.initialize()
                return await op(session)
    eff_read = read_timeout if read_timeout is not None else timeout
    t = httpx.Timeout(timeout, read=eff_read)
    async with httpx.AsyncClient(timeout=t, follow_redirects=True, trust_env=False) as hc:
        async with streamable_http_client(mcp_url, http_client=hc) as (reader, writer, _):
            async with ClientSession(reader, writer) as session:
                await session.initialize()
                return await op(session)
