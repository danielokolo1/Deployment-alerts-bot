"""Telegram message formatting (HTML parse mode)."""
from __future__ import annotations

import html
import time
from datetime import datetime, timezone
from typing import Optional
from zoneinfo import ZoneInfo

from .config import ChainConfig
from .models import STAGE_LABEL, Deployment, Stage

CHAIN_EMOJI = {"bsc": "🟡", "solana": "🟣", "ethereum": "🔷", "robinhood": "🪶", "core": "🟠", "base": "🔵"}


def esc(s) -> str:
    return html.escape(str(s), quote=False) if s is not None else ""


def short(s: Optional[str], n: int = 6) -> str:
    if not s:
        return "?"
    return s if len(s) <= 2 * n + 1 else f"{s[:n]}…{s[-n + 2:]}"


def tzinfo(name: str):
    try:
        return ZoneInfo(name)
    except Exception:  # noqa: BLE001
        return timezone.utc


def fmt_time(ts: Optional[float], tz: str = "UTC", with_seconds: bool = True) -> str:
    if not ts:
        return "unknown"
    z = tzinfo(tz)
    dt = datetime.fromtimestamp(ts, z)
    return dt.strftime("%Y-%m-%d %H:%M:%S" if with_seconds else "%Y-%m-%d %H:%M") + f" {dt.tzname()}"


def ago(ts: Optional[float]) -> str:
    if not ts:
        return "never"
    d = time.time() - ts
    if d < 0:
        d = 0
    if d < 60:
        return f"{d:.0f}s ago"
    if d < 3600:
        return f"{d / 60:.0f}m ago"
    if d < 86400:
        return f"{d / 3600:.1f}h ago"
    return f"{d / 86400:.1f}d ago"


def chain_label(cfg: Optional[ChainConfig], key: str) -> str:
    return f"{CHAIN_EMOJI.get(key, '⛓️')} {cfg.name if cfg else key}"


SOURCE_LABEL = {
    "direct": "Direct contract deployment",
    "factory": "Created by factory / launchpad contract",
    "trace": "Internal CREATE (trace)",
    "pump.fun": "pump.fun launch",
    "spl": "SPL Token mint",
    "token-2022": "Token-2022 mint",
    "lp": "Liquidity-pool token",
}


def format_deployment(dep: Deployment, cfg: Optional[ChainConfig], tz: str = "UTC") -> str:
    kind = "TOKEN" if dep.is_token else "CONTRACT"
    if dep.stage == Stage.PENDING:
        title = f"⏳ PENDING {kind} DEPLOYMENT"
    elif dep.stage == Stage.DROPPED:
        title = f"⚠️ {kind} DEPLOYMENT DROPPED"
    else:
        title = f"🚀 NEW {kind} DEPLOYED"
    lines = [f"<b>{title}</b> · {esc(chain_label(cfg, dep.chain))}", ""]
    stage = STAGE_LABEL[dep.stage]
    if dep.stage == Stage.INCLUDED and dep.block_number is not None:
        stage = f"📦 IN BLOCK #{dep.block_number:,}: awaiting confirmation"
    if dep.stage == Stage.CONFIRMED and dep.confirm_note:
        stage = f"✅ CONFIRMED ({esc(dep.confirm_note)})"
    elif dep.confirm_note and dep.stage in (Stage.DROPPED, Stage.PENDING, Stage.INCLUDED):
        stage += f"\n<i>{esc(dep.confirm_note)}</i>"
    lines.append(f"<b>Status:</b> {stage}")
    name = esc(dep.name) if dep.name else "<i>not available yet</i>"
    symbol = f"${esc(dep.symbol)}" if dep.symbol else "<i>not available yet</i>"
    lines.append(f"<b>Name:</b> {name}")
    lines.append(f"<b>Symbol:</b> {symbol}")
    if dep.total_supply:
        lines.append(f"<b>Supply:</b> {esc(dep.total_supply)}")
    addr_label = "Mint" if cfg and cfg.type == "solana" else "Contract"
    if dep.stage == Stage.PENDING:
        addr_label += " (predicted)"
    lines.append(f"<b>{addr_label}:</b> <code>{esc(dep.address)}</code>")
    if dep.deployer:
        dl = cfg.explorer_account(dep.deployer) if cfg else ""
        lines.append(f"<b>Deployer:</b> <a href=\"{esc(dl)}\">{esc(short(dep.deployer))}</a> <code>{esc(dep.deployer)}</code>")
    txl = cfg.explorer_tx(dep.tx_hash) if cfg else ""
    lines.append(f"<b>{'Signature' if cfg and cfg.type == 'solana' else 'Tx'}:</b> <a href=\"{esc(txl)}\">{esc(short(dep.tx_hash, 8))}</a>")
    if dep.block_number is not None and dep.stage != Stage.INCLUDED:
        lines.append(f"<b>{'Slot' if cfg and cfg.type == 'solana' else 'Block'}:</b> {dep.block_number:,}")
    when = fmt_time(dep.timestamp, tz) if dep.timestamp else "not in a block yet"
    lines.append(f"<b>Deployed:</b> {when}")
    lat = ""
    if dep.timestamp and dep.stage != Stage.PENDING:
        lat = f" (+{max(0.0, dep.detected_at - dep.timestamp):.1f}s after block)"
    lines.append(f"<b>Detected:</b> {fmt_time(dep.detected_at, tz)}{lat}")
    from .launchpads import deployment_method
    method, lp = deployment_method(dep, cfg)
    lines.append(f"<b>Deployment Method:</b> {method}" + (f" · {esc(lp)}" if lp else ""))
    src = SOURCE_LABEL.get(dep.source, dep.source)
    if dep.factory and dep.source in ("factory", "trace"):
        src += f" <code>{esc(dep.factory)}</code>"
    lines.append(f"<b>Source:</b> {src}")
    return "\n".join(lines)
