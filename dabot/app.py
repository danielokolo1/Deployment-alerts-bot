"""Application container: config, database, dispatcher and one monitor per chain."""
from __future__ import annotations

import asyncio
import logging
from typing import Optional

from .config import ChainConfig, Config
from .db import Database
from .dispatcher import Dispatcher
from .models import ChainState
from .monitors.base import BaseMonitor
from .monitors.evm import EvmMonitor
from .monitors.solana import SolanaMonitor

log = logging.getLogger(__name__)

MONITOR_TYPES = {"evm": EvmMonitor, "solana": SolanaMonitor}


class App:
    def __init__(self, cfg: Config, db: Database, disp: Dispatcher):
        self.cfg = cfg
        self.db = db
        self.disp = disp
        self.monitors: dict[str, BaseMonitor] = {}
        self.background: list[asyncio.Task] = []
        for key, c in cfg.chains.items():
            cls = MONITOR_TYPES.get(c.type)
            if cls is None:
                log.error("unknown chain type %s for %s", c.type, key)
                continue
            self.monitors[key] = cls(c, disp, db)

    def chain(self, key: str) -> Optional[ChainConfig]:
        return self.cfg.chains.get(key)

    def chain_enabled(self, key: str) -> bool:
        c = self.cfg.chains.get(key)
        return bool(c and c.enabled and self.disp.s(f"chain_{key}_enabled", "1") == "1")

    def start_monitors(self) -> None:
        for key, m in self.monitors.items():
            if self.chain_enabled(key):
                m.start()
            else:
                m.status.state = ChainState.DISABLED

    async def set_chain_enabled(self, key: str, on: bool) -> None:
        await self.db.set_setting(f"chain_{key}_enabled", "1" if on else "0")
        await self.disp.reload_settings()
        m = self.monitors.get(key)
        if not m:
            return
        if on and self.chain_enabled(key):
            m.status.state = ChainState.STARTING
            m.start()
        elif not on:
            await m.stop()

    async def stop(self) -> None:
        for m in self.monitors.values():
            await m.stop()
        for t in self.background:
            t.cancel()
        await asyncio.gather(*self.background, return_exceptions=True)
