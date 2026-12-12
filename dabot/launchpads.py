"""Known launchpads / token factories per chain, used to label how a token was created.

Detection itself does not depend on this list: every chain monitor finds new tokens generically
(EVM: first mint from the zero address by a contract that did not exist before; Solana: pump.fun
create events plus SPL token metadata creation). This list adds the launchpad's name to alerts and
lets the EVM monitor accept tokens minted through a known launchpad without further checks.

Add your own in config.toml, per chain:

    [chains.bsc.launchpads]
    "My Launchpad" = ["0xFactoryAddress1", "0xFactoryAddress2"]
"""
from __future__ import annotations

from typing import Optional

PUMP_PROGRAM = "6EF8rrecthR5Dkzon8Nwu78hRvfCKubJ14M5uBEwF6P"
LAUNCHLAB_PROGRAM = "LanMV9sAd7wArD4vJFi2qDdfnVhFxYSUg6eADduJ3uj"

BUILTIN: dict[str, dict[str, str]] = {
    "bsc": {
        "0xe2ce6ab80874fa9fa2aae65d277dd6b8e65c9de0": "Flap",        # Flap portal
        "0x1de460f363af910f51726def188f9004276bf4bc": "Flap",        # Flap launchpad
        "0x5c952063c7fc8610ffdb798152d69f0b9550762b": "Four.meme",   # Four.meme exchange proxy / factory
    },
    "robinhood": {
        "0x26605f322f7ff986f381bb9a6e3f5dab0beaeb09": "Flap",        # Flap router proxy
    },
    "base": {
        "0xe85a59c628f7d27878aceb4bf3b35733630083a9": "Clanker",     # Clanker v4 factory
        "0x375c15db32d28cecdcab5c03ab889bf15cbd2c5e": "Clanker",     # Clanker v3.1 factory
        "0x777777751622c0d3258f214f9df38e35bf45baf3": "Zora",        # Zora coin factory
        "0x660eaaedebc968f8f3694354fa8ec0b4c5ba8d12": "Bankr (Doppler)",  # Doppler Airlock used by Bankr
    },
    "solana": {
        PUMP_PROGRAM: "pump.fun",
        LAUNCHLAB_PROGRAM: "Raydium LaunchLab (letsbonk.fun)",
        "dbcij3LWUppWqq96dh6gJWwBifmcGfLSB5D4DuSMaqN": "Meteora Dynamic Bonding Curve",
        "MoonCVVNZFSYkqNXP6bxHLPL6QQJiMagDL3qcqUQTrG": "Moonshot",
    },
}

# vanity address suffixes some launchpads give every token (hint only, used when the factory is unknown)
VANITY_HINTS: dict[str, dict[str, str]] = {
    "bsc": {"8888": "Flap", "7777": "Flap", "4444": "Four.meme"},
    "robinhood": {"8888": "Flap", "7777": "Flap"},
}


def _norm(a: str) -> str:
    a = (a or "").strip()
    return a.lower() if a.startswith("0x") else a


def registry(cfg) -> dict[str, str]:
    """address -> launchpad name, built-ins plus the chain's `launchpads` config."""
    out = {_norm(k): v for k, v in BUILTIN.get(cfg.key, {}).items()}
    for name, addrs in (getattr(cfg, "launchpads", None) or {}).items():
        if isinstance(addrs, str):
            addrs = [addrs]
        for a in addrs or []:
            out[_norm(a)] = name
    return out


def launchpad_name(cfg, address: Optional[str]) -> Optional[str]:
    if not cfg or not address:
        return None
    return registry(cfg).get(_norm(address))


def vanity_hint(chain: str, token: str) -> Optional[str]:
    t = _norm(token)
    for suffix, name in VANITY_HINTS.get(chain, {}).items():
        if t.endswith(suffix):
            return name
    return None


TRADITIONAL_SOURCES = {"direct", "spl", "token-2022", "trace-direct"}


def deployment_method(dep, cfg) -> tuple[str, Optional[str]]:
    """("Traditional" | "Launchpad", launchpad name or None) for a stored deployment."""
    if dep.source in TRADITIONAL_SOURCES and not launchpad_name(cfg, dep.factory):
        return "Traditional", None
    name = launchpad_name(cfg, dep.factory)
    if name:
        return "Launchpad", name
    if dep.source == "pump.fun":
        return "Launchpad", "pump.fun"
    hint = vanity_hint(dep.chain, dep.address)
    if hint:
        return "Launchpad", f"{hint} (identified by address suffix)"
    if dep.factory:
        return "Launchpad", f"Unlisted factory contract {dep.factory}"
    return "Launchpad", None
