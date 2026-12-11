"""Small EVM helpers: keccak, RLP, contract address prediction, ABI string decoding."""
from __future__ import annotations

from typing import Optional

from Crypto.Hash import keccak as _keccak

ZERO_ADDRESS = "0x" + "0" * 40
ZERO_TOPIC = "0x" + "0" * 64
TRANSFER_TOPIC = "0xddf252ad1be2c89b69c2b068fc378daa952ba7f163c4a11628f55a4df523b3ef"

SEL_NAME = "0x06fdde03"
SEL_SYMBOL = "0x95d89b41"
SEL_DECIMALS = "0x313ce567"
SEL_TOTAL_SUPPLY = "0x18160ddd"


def keccak256(data: bytes) -> bytes:
    h = _keccak.new(digest_bits=256)
    h.update(data)
    return h.digest()


def to_checksum(addr: str) -> str:
    a = addr.lower().replace("0x", "")
    h = keccak256(a.encode()).hex()
    return "0x" + "".join(c.upper() if int(h[i], 16) >= 8 else c for i, c in enumerate(a))


def _rlp_bytes(b: bytes) -> bytes:
    if len(b) == 1 and b[0] < 0x80:
        return b
    if len(b) <= 55:
        return bytes([0x80 + len(b)]) + b
    lb = len(b).to_bytes((len(b).bit_length() + 7) // 8, "big")
    return bytes([0xB7 + len(lb)]) + lb + b


def _rlp_list(items: list[bytes]) -> bytes:
    payload = b"".join(items)
    if len(payload) <= 55:
        return bytes([0xC0 + len(payload)]) + payload
    lp = len(payload).to_bytes((len(payload).bit_length() + 7) // 8, "big")
    return bytes([0xF7 + len(lp)]) + lp + payload


def _int_bytes(n: int) -> bytes:
    return b"" if n == 0 else n.to_bytes((n.bit_length() + 7) // 8, "big")


def create_address(sender: str, nonce: int) -> str:
    """Address of a contract created by `sender` with `nonce` (CREATE)."""
    s = bytes.fromhex(sender.lower().replace("0x", ""))
    enc = _rlp_list([_rlp_bytes(s), _rlp_bytes(_int_bytes(nonce))])
    return "0x" + keccak256(enc)[12:].hex()


def hex_to_int(v) -> Optional[int]:
    if v is None:
        return None
    if isinstance(v, int):
        return v
    try:
        return int(v, 16)
    except (TypeError, ValueError):
        return None


def topic_to_address(topic: str) -> str:
    return "0x" + topic[-40:].lower()


def _clean(s: str) -> Optional[str]:
    s = s.replace("\x00", "").strip()
    s = "".join(ch for ch in s if ch.isprintable())
    return s[:64] or None


def decode_abi_string(result: Optional[str]) -> Optional[str]:
    """Decode an eth_call result that should be `string` (or legacy `bytes32`)."""
    if not result or result == "0x":
        return None
    try:
        data = bytes.fromhex(result[2:])
    except ValueError:
        return None
    if len(data) == 32:  # bytes32 (e.g. old MKR-style tokens)
        try:
            return _clean(data.decode("utf-8", "ignore"))
        except Exception:
            return None
    if len(data) >= 64:
        try:
            offset = int.from_bytes(data[0:32], "big")
            length = int.from_bytes(data[offset:offset + 32], "big")
            if length > 1024 or offset + 32 + length > len(data):
                return None
            return _clean(data[offset + 32: offset + 32 + length].decode("utf-8", "ignore"))
        except Exception:
            return None
    return None


def decode_uint(result: Optional[str]) -> Optional[int]:
    if not result or result == "0x":
        return None
    try:
        data = bytes.fromhex(result[2:])
    except ValueError:
        return None
    if len(data) < 32:
        return None
    return int.from_bytes(data[:32], "big")


def format_supply(raw: Optional[int], decimals: Optional[int]) -> Optional[str]:
    if raw is None:
        return None
    d = decimals or 0
    if d > 77:
        return str(raw)
    whole = raw / (10 ** d) if d else raw
    for unit, div in (("T", 1e12), ("B", 1e9), ("M", 1e6), ("K", 1e3)):
        if whole >= div:
            return f"{whole / div:,.2f}{unit}"
    return f"{whole:,.4g}"
