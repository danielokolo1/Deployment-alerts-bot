"""Configuration loading (config.toml + environment variables)."""
from __future__ import annotations

import os
import re
import tomllib
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional

_ENV = re.compile(r"\$\{([A-Z0-9_]+)\}")


def _expand(v):
    if isinstance(v, str):
        return _ENV.sub(lambda m: os.environ.get(m.group(1), ""), v).strip()
    if isinstance(v, list):
        return [x for x in (_expand(i) for i in v) if x not in ("", None)]
    if isinstance(v, dict):
        return {k: _expand(x) for k, x in v.items()}
    return v


@dataclass
class ChainConfig:
    key: str
    type: str                     # evm | solana
    name: str
    short: str
    explorer: str
    chain_id: Optional[int] = None
    native: str = ""
    wss: list[str] = field(default_factory=list)
    http: list[str] = field(default_factory=list)
    block_time: float = 1.0
    confirm: str = "depth:1"
    pending: bool = False
    # EVM:    "lean" (default, free-tier friendly: token creations found from first-mint logs,
    #          pushed by a WebSocket `logs` subscription, ~0 calls per block)
    #         "full" (fetch every block + receipts: also catches non-token contracts; heavy)
    # Solana: "launchpads" (default, free-tier friendly: pump.fun creations from logs, 0 calls per token)
    #         "all_mints" (every SPL/Token-2022 mint; needs a paid endpoint)
    mode: str = ""
    pumpportal: str = ""          # solana: optional PumpPortal websocket as an extra pump.fun source
    trace_internal_creates: bool = False
    detect_factory_tokens: bool = True
    max_catchup_blocks: int = 200
    poll_interval: float = 1.0
    stall_timeout: Optional[float] = None
    workers: int = 8              # solana tx-resolution workers
    skip_nft_mints: bool = True   # solana
    detect_spl_creations: bool = True   # solana: also catch ordinary SPL tokens (Metaplex metadata creation)
    lookup_http: str = ""         # solana: HTTP RPC used for those lookups (default: the last `http` entry)
    launchpads: dict = field(default_factory=dict)   # extra launchpads: {"Name" = ["factory address", ...]}
    enabled: bool = True

    @property
    def stall_seconds(self) -> float:
        return self.stall_timeout or max(30.0, self.block_time * 20)

    def explorer_address(self, addr: str) -> str:
        if self.type == "solana":
            return f"{self.explorer}/token/{addr}"
        return f"{self.explorer}/address/{addr}"

    def explorer_account(self, addr: str) -> str:
        if self.type == "solana":
            return f"{self.explorer}/account/{addr}"
        return f"{self.explorer}/address/{addr}"

    def explorer_tx(self, tx: str) -> str:
        return f"{self.explorer}/tx/{tx}"


@dataclass
class Config:
    bot_token: str
    admin_ids: list[int]
    alert_chat_ids: list[int]
    db_path: str
    chains: dict[str, ChainConfig]
    log_level: str = "INFO"


def _bundled_chains(user_path: Path) -> dict:
    for cand in (user_path.parent / "config.example.toml",
                 Path(__file__).resolve().parent.parent / "config.example.toml"):
        try:
            if cand.exists() and cand.resolve() != user_path.resolve():
                return _expand(tomllib.loads(cand.read_text())).get("chains", {})
        except Exception:
            continue
    return {}


def load_config(path: str | os.PathLike = "config.toml") -> Config:
    p = Path(path)
    if not p.exists():
        raise SystemExit(f"Config file {p} not found. Copy config.example.toml to config.toml.")
    raw = _expand(tomllib.loads(p.read_text()))
    tg = raw.get("telegram", {})
    token = tg.get("token") or os.environ.get("TELEGRAM_BOT_TOKEN", "")
    admins_raw = str(tg.get("admin_ids") or os.environ.get("TELEGRAM_ADMIN_IDS", ""))
    admins = [int(x) for x in re.split(r"[,\s]+", admins_raw) if x.strip().lstrip("-").isdigit()]
    extra = [int(x) for x in re.split(r"[,\s]+", str(tg.get("alert_chat_ids", ""))) if x.strip().lstrip("-").isdigit()]
    chains: dict[str, ChainConfig] = {}
    raw_chains = dict(raw.get("chains", {}))
    # Chains added to the bot after install (e.g. Base) are taken from the bundled example config,
    # so an existing config.toml picks them up on update without editing.
    for key, c in _bundled_chains(p).items():
        raw_chains.setdefault(key, c)
    for key, c in raw_chains.items():
        known = set(ChainConfig.__dataclass_fields__)
        chains[key] = ChainConfig(key=key, **{k: v for k, v in c.items() if k in known and k != "key"})
    return Config(
        bot_token=token,
        admin_ids=admins,
        alert_chat_ids=extra,
        db_path=raw.get("database", {}).get("path", "data/bot.db"),
        chains=chains,
        log_level=raw.get("logging", {}).get("level", "INFO"),
    )
