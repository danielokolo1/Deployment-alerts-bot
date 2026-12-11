"""Minimal, fast JSON-RPC clients over WebSocket and HTTP.

Written directly on `websockets`/`aiohttp` (no heavy SDK) so we control
subscription dispatch, timeouts and reconnect behaviour precisely.
"""
from __future__ import annotations

import asyncio
import itertools
import json
import logging
from typing import Any, Callable, Optional

import aiohttp
import websockets

log = logging.getLogger(__name__)


class RpcError(Exception):
    def __init__(self, message: str, code: Optional[int] = None):
        super().__init__(message)
        self.code = code


class ConnectionLost(Exception):
    pass


def _redact(url: str) -> str:
    """Hide API keys in URLs for logs and the status screen."""
    if "://" not in url:
        return url
    scheme, rest = url.split("://", 1)
    host = rest.split("/", 1)[0].split("?", 1)[0]
    if "@" in host:
        host = host.split("@", 1)[1]
    return f"{scheme}://{host}/…" if len(rest) > len(host) else f"{scheme}://{host}"


redact_url = _redact


class WsJsonRpc:
    """JSON-RPC over a single WebSocket with subscription support.

    Subscription handlers must be fast and non-blocking (they normally just
    push into an asyncio.Queue owned by the monitor).
    """

    def __init__(self, url: str, request_timeout: float = 15.0):
        self.url = url
        self.request_timeout = request_timeout
        self._ws = None
        self._ids = itertools.count(1)
        self._pending: dict[int, asyncio.Future] = {}
        self._subs: dict[Any, Callable[[Any], None]] = {}
        self._early: dict[Any, list] = {}
        self._reader: Optional[asyncio.Task] = None
        self.closed = asyncio.Event()
        self.close_reason: Optional[str] = None

    async def connect(self) -> None:
        self._ws = await websockets.connect(
            self.url,
            max_size=64 * 1024 * 1024,
            ping_interval=20,
            ping_timeout=20,
            open_timeout=15,
            close_timeout=5,
        )
        self._reader = asyncio.create_task(self._read_loop(), name=f"ws-reader {_redact(self.url)}")

    async def _read_loop(self) -> None:
        try:
            async for raw in self._ws:
                try:
                    msg = json.loads(raw)
                except ValueError:
                    continue
                for m in msg if isinstance(msg, list) else [msg]:
                    self._dispatch(m)
            self.close_reason = "server closed connection"
        except Exception as e:  # noqa: BLE001
            self.close_reason = f"{type(e).__name__}: {e}"
        finally:
            for fut in self._pending.values():
                if not fut.done():
                    fut.set_exception(ConnectionLost(self.close_reason or "closed"))
            self._pending.clear()
            self.closed.set()

    def _dispatch(self, m: dict) -> None:
        mid = m.get("id")
        if mid is not None and mid in self._pending:
            fut = self._pending.pop(mid)
            if fut.done():
                return
            if m.get("error"):
                err = m["error"]
                fut.set_exception(RpcError(str(err.get("message", err)), err.get("code")))
            else:
                fut.set_result(m.get("result"))
            return
        params = m.get("params")
        if isinstance(params, dict) and "subscription" in params:
            sid = params["subscription"]
            handler = self._subs.get(sid)
            if handler is None:
                # notification raced ahead of the subscribe response
                self._early.setdefault(sid, []).append(params.get("result"))
                return
            try:
                handler(params.get("result"))
            except Exception:  # noqa: BLE001
                log.exception("subscription handler failed")

    async def request(self, method: str, params: Optional[list] = None, timeout: Optional[float] = None) -> Any:
        if self._ws is None or self.closed.is_set():
            raise ConnectionLost(self.close_reason or "not connected")
        mid = next(self._ids)
        fut = asyncio.get_running_loop().create_future()
        self._pending[mid] = fut
        try:
            await self._ws.send(json.dumps({"jsonrpc": "2.0", "id": mid, "method": method, "params": params or []}))
        except Exception as e:  # noqa: BLE001
            self._pending.pop(mid, None)
            raise ConnectionLost(str(e)) from e
        try:
            return await asyncio.wait_for(fut, timeout or self.request_timeout)
        finally:
            self._pending.pop(mid, None)

    async def subscribe(self, method: str, params: list, handler: Callable[[Any], None]) -> Any:
        sid = await self.request(method, params)
        self._subs[sid] = handler
        for item in self._early.pop(sid, []):
            handler(item)
        return sid

    async def close(self) -> None:
        if self._ws is not None:
            try:
                await self._ws.close()
            except Exception:  # noqa: BLE001
                pass
        if self._reader is not None:
            self._reader.cancel()
            try:
                await self._reader
            except BaseException:  # noqa: BLE001
                pass
        self.closed.set()


class HttpJsonRpc:
    def __init__(self, url: str, request_timeout: float = 15.0):
        self.url = url
        self.request_timeout = request_timeout
        self._session: Optional[aiohttp.ClientSession] = None
        self._ids = itertools.count(1)
        self.closed = asyncio.Event()  # never set by itself; for API symmetry

    async def connect(self) -> None:
        self._session = aiohttp.ClientSession(
            timeout=aiohttp.ClientTimeout(total=self.request_timeout),
            trust_env=True,
            connector=aiohttp.TCPConnector(limit=32, keepalive_timeout=60),
        )

    async def request(self, method: str, params: Optional[list] = None, timeout: Optional[float] = None) -> Any:
        body = {"jsonrpc": "2.0", "id": next(self._ids), "method": method, "params": params or []}
        res = await self._post(body)
        if res.get("error"):
            err = res["error"]
            raise RpcError(str(err.get("message", err)), err.get("code"))
        return res.get("result")

    async def batch(self, calls: list[tuple[str, list]]) -> list[Any]:
        """Send many calls in one HTTP round trip. Errors are returned as RpcError instances."""
        if not calls:
            return []
        start = next(self._ids)
        body = [{"jsonrpc": "2.0", "id": start + i, "method": m, "params": p} for i, (m, p) in enumerate(calls)]
        for _ in range(len(calls) - 1):
            next(self._ids)
        res = await self._post(body)
        if isinstance(res, dict):  # provider rejected batching
            err = res.get("error") or {}
            raise RpcError(str(err.get("message", "batch rejected")), err.get("code"))
        by_id = {r.get("id"): r for r in res}
        out = []
        for i in range(len(calls)):
            r = by_id.get(start + i, {})
            out.append(RpcError(str(r["error"].get("message")), r["error"].get("code")) if r.get("error") else r.get("result"))
        return out

    async def _post(self, body):
        assert self._session is not None, "call connect() first"
        try:
            async with self._session.post(self.url, json=body) as resp:
                if resp.status == 429:
                    raise RpcError("rate limited (HTTP 429)", 429)
                if resp.status >= 400:
                    raise RpcError(f"HTTP {resp.status}", resp.status)
                return await resp.json(content_type=None)
        except (aiohttp.ClientError, asyncio.TimeoutError) as e:
            raise ConnectionLost(f"{type(e).__name__}: {e}") from e

    async def close(self) -> None:
        if self._session is not None:
            await self._session.close()


async def gather_calls(rpc, calls: list[tuple[str, list]]) -> list[Any]:
    """Run several calls concurrently on WS, or as one batch over HTTP.

    Individual failures come back as exception instances instead of raising.
    """
    if isinstance(rpc, HttpJsonRpc) and len(calls) > 1:
        try:
            return await rpc.batch(calls)
        except RpcError:
            pass  # fall back to parallel single calls
    return await asyncio.gather(*(rpc.request(m, p) for m, p in calls), return_exceptions=True)
