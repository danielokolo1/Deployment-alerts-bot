"""Common monitor plumbing: status, reconnect loop with backoff, endpoint rotation."""
from __future__ import annotations

import asyncio
import collections
import logging
import time
from typing import Optional, Protocol

from ..config import ChainConfig
from ..models import ActivityEvent, ChainState, Deployment
from ..rpc import redact_url

log = logging.getLogger(__name__)


class Sink(Protocol):
    async def on_deployment(self, dep: Deployment) -> None: ...
    async def on_activity(self, ev: ActivityEvent) -> None: ...
    async def on_error(self, chain: str, message: str) -> None: ...
    def watched_addresses(self, chain: str) -> set[str]: ...
    def wants_lookups(self) -> bool: ...


class StallError(Exception):
    pass


class ChainStatus:
    def __init__(self, chain: str):
        self.chain = chain
        self.state = ChainState.STARTING
        self.endpoint: Optional[str] = None
        self.mode: str = "-"
        self.last_block: Optional[int] = None
        self.last_update: Optional[float] = None
        self.started_at = time.time()
        self.connected_since: Optional[float] = None
        self.reconnects = 0
        self.errors = 0
        self.last_error: Optional[str] = None
        self.last_error_at: Optional[float] = None
        self.detected = 0
        self.pending_supported: Optional[bool] = None
        self.latencies: collections.deque[float] = collections.deque(maxlen=100)

    def record_latency(self, seconds: float) -> None:
        if 0 <= seconds < 3600:
            self.latencies.append(seconds)

    @property
    def avg_latency(self) -> Optional[float]:
        return sum(self.latencies) / len(self.latencies) if self.latencies else None


class BaseMonitor:
    def __init__(self, cfg: ChainConfig, sink: Sink):
        self.cfg = cfg
        self.sink = sink
        self.status = ChainStatus(cfg.key)
        self._task: Optional[asyncio.Task] = None
        self._endpoint_idx = 0
        self.log = logging.getLogger(f"monitor.{cfg.key}")

    # endpoints: WSS first (all of them), then HTTP polling as the last resort
    def endpoints(self) -> list[tuple[str, str]]:
        eps = [("ws", u) for u in self.cfg.wss] + [("http", u) for u in self.cfg.http]
        return eps

    def start(self) -> None:
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._run_forever(), name=f"monitor-{self.cfg.key}")

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except BaseException:  # noqa: BLE001
                pass
            self._task = None
        self.status.state = ChainState.DISABLED

    @property
    def running(self) -> bool:
        return self._task is not None and not self._task.done()

    async def _run_forever(self) -> None:
        backoff = 1.0
        eps = self.endpoints()
        if not eps:
            self.status.state = ChainState.OFFLINE
            self.status.last_error = "no RPC endpoints configured"
            await self.sink.on_error(self.cfg.key, self.status.last_error)
            return
        while True:
            mode, url = eps[self._endpoint_idx % len(eps)]
            self.status.endpoint = redact_url(url)
            self.status.mode = "WebSocket" if mode == "ws" else "HTTP polling"
            started = time.time()
            try:
                await self.session(mode, url)
                raise ConnectionError("session ended")
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001
                msg = f"{type(e).__name__}: {e}"[:300]
                self.status.errors += 1
                self.status.last_error = msg
                self.status.last_error_at = time.time()
                self.status.state = ChainState.RECONNECTING
                self.status.reconnects += 1
                self.status.connected_since = None
                self.log.warning("connection to %s failed: %s", redact_url(url), msg)
                await self.sink.on_error(self.cfg.key, f"[{redact_url(url)}] {msg}")
                # healthy session for a while -> reset backoff and retry same endpoint first
                if time.time() - started > 60:
                    backoff = 1.0
                else:
                    self._endpoint_idx += 1
                    if self._endpoint_idx % len(eps) == 0:
                        backoff = min(backoff * 2, 30.0)
                        if backoff >= 30.0:
                            self.status.state = ChainState.OFFLINE
                await asyncio.sleep(backoff)

    async def session(self, mode: str, url: str) -> None:  # pragma: no cover - abstract
        raise NotImplementedError

    def mark_online(self) -> None:
        if self.status.state != ChainState.ONLINE:
            self.status.connected_since = time.time()
        self.status.state = ChainState.ONLINE
        self.status.last_update = time.time()
