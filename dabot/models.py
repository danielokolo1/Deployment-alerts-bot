"""Shared data types."""
from __future__ import annotations

import enum
import time
from dataclasses import dataclass, field
from typing import Optional


class Stage(enum.IntEnum):
    """Lifecycle of a deployment. Higher value = further along (except DROPPED)."""
    PENDING = 1     # seen in mempool, not in a block
    INCLUDED = 2    # in a block, receipt successful, not yet past confirmation rule
    CONFIRMED = 3   # passed the chain's confirmation rule
    DROPPED = 9     # disappeared (reorg / replaced / never mined)


STAGE_LABEL = {
    Stage.PENDING: "⏳ PENDING: seen in mempool, NOT in a block yet",
    Stage.INCLUDED: "📦 IN BLOCK: included, awaiting confirmation",
    Stage.CONFIRMED: "✅ CONFIRMED",
    Stage.DROPPED: "⚠️ DROPPED: not on chain (reorged, replaced or never mined)",
}


class ChainState(str, enum.Enum):
    STARTING = "Starting"
    ONLINE = "Online"
    RECONNECTING = "Reconnecting"
    OFFLINE = "Offline"
    DISABLED = "Disabled"


STATE_EMOJI = {
    ChainState.STARTING: "🟡",
    ChainState.ONLINE: "🟢",
    ChainState.RECONNECTING: "🟠",
    ChainState.OFFLINE: "🔴",
    ChainState.DISABLED: "⚪",
}


@dataclass
class Deployment:
    chain: str
    address: str                     # contract address / mint address
    tx_hash: str                     # tx hash / signature
    deployer: Optional[str]
    stage: Stage
    block_number: Optional[int] = None
    block_hash: Optional[str] = None
    timestamp: Optional[int] = None  # on-chain block time (unix seconds)
    detected_at: float = field(default_factory=time.time)
    name: Optional[str] = None
    symbol: Optional[str] = None
    decimals: Optional[int] = None
    total_supply: Optional[str] = None
    is_token: bool = False
    source: str = "direct"           # direct | factory | trace | pump.fun | spl
    factory: Optional[str] = None    # factory contract / program that created it
    confirm_note: Optional[str] = None
    id: Optional[int] = None         # db row id

    @property
    def has_metadata(self) -> bool:
        return bool(self.name or self.symbol)


@dataclass
class ActivityEvent:
    """On-chain activity for a watched token."""
    chain: str
    address: str
    tx_hash: str
    kind: str          # transfer | mint | burn | tx
    block_number: Optional[int] = None
    detail: str = ""
