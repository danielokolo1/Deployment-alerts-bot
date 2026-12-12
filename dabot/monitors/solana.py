"""Solana monitor: new SPL / Token-2022 mints.

Default ("launchpads") mode, two independent detectors on one websocket:
* pump.fun: logsSubscribe(mentions pump.fun mint authority) -> CreateEvent decoded from logs (0 RPC calls).
* Every other token, traditional or launchpad (Raydium LaunchLab / letsbonk, Meteora DBC, Moonshot,
  plain SPL tools...): logsSubscribe(mentions Metaplex Token Metadata) at `confirmed`; a "create
  metadata" transaction gives the token its name and ticker. It is resolved with getTransaction +
  getAccountInfo on the lookup endpoint (only while the watchlist is not empty), NFTs are skipped.

* logsSubscribe(mentions Token program / Token-2022) at `processed` commitment.
  Any successful tx whose logs contain InitializeMint / InitializeMint2 creates a mint.
* pump.fun fast path: its CreateEvent ("Program data:" log) contains mint, name, symbol and
  creator, so we alert at `processed` (📦 IN BLOCK) without waiting for getTransaction.
* Every candidate is then resolved with getTransaction(jsonParsed) at `confirmed`
  (✅ CONFIRMED). Solana does not serve getTransaction at `processed`.
"""
from __future__ import annotations

import asyncio
import base64
import hashlib
import struct
import time
from typing import Any, Optional

from solders.pubkey import Pubkey

from ..config import ChainConfig
from ..db import Database
from ..evmutil import format_supply
from ..launchpads import registry
from ..models import ActivityEvent, Deployment, Stage
from ..rpc import ConnectionLost, HttpJsonRpc, RpcError, WsJsonRpc
from .base import BaseMonitor, Sink, StallError
from .evm import LRUSet

TOKEN_PROGRAM = "TokenkegQfeZyiNwAJbNbGKPFXCWuBvf9Ss623VQ5DA"
TOKEN_2022 = "TokenzQdBNbLqP5VEhdkAS6EPFLC1PHnBqCXEpPxuEb"
PUMP_PROGRAM = "6EF8rrecthR5Dkzon8Nwu78hRvfCKubJ14M5uBEwF6P"
LAUNCHLAB_PROGRAM = "LanMV9sAd7wArD4vJFi2qDdfnVhFxYSUg6eADduJ3uj"
METAPLEX = "metaqbxxUerdq28cj1RbAWkYQm3ybzjb6a8bt518x1s"
PUMP_CREATE_DISC = hashlib.sha256(b"event:CreateEvent").digest()[:8]
# PDA(["mint-authority"], pump program): appears only in pump.fun token-creation transactions,
# so subscribing to it gives every launch and nothing else (very low traffic).
PUMP_MINT_AUTHORITY = "TSLvdd1pWpHVjahSpsvCXUbgwsL3JAcvokwaKt1eokM"
PUMPPORTAL_DEFAULT = "wss://pumpportal.fun/api/data"
CONFIRM_NOTE = "confirmed commitment (supermajority of stake voted)"


def _borsh_str(data: bytes, off: int) -> tuple[str, int]:
    (n,) = struct.unpack_from("<I", data, off)
    if n > 512:
        raise ValueError("string too long")
    s = data[off + 4: off + 4 + n]
    if len(s) != n:
        raise ValueError("truncated")
    return s.decode("utf-8").replace("\x00", "").strip(), off + 4 + n


def decode_pump_create(b64: str) -> Optional[dict]:
    """Decode pump.fun CreateEvent: name, symbol, uri, mint, bonding_curve, user, ..."""
    try:
        data = base64.b64decode(b64)
    except Exception:  # noqa: BLE001
        return None
    if len(data) < 8 + 12 + 96 or data[:8] != PUMP_CREATE_DISC:
        return None
    try:
        off = 8
        name, off = _borsh_str(data, off)
        symbol, off = _borsh_str(data, off)
        uri, off = _borsh_str(data, off)
        mint = str(Pubkey.from_bytes(data[off: off + 32]))
        bonding = str(Pubkey.from_bytes(data[off + 32: off + 64]))
        user = str(Pubkey.from_bytes(data[off + 64: off + 96]))
    except Exception:  # noqa: BLE001
        return None
    if not name.isprintable() or not symbol.isprintable():
        return None
    return {"name": name[:64], "symbol": symbol[:32], "uri": uri, "mint": mint, "bonding_curve": bonding, "user": user}


def parse_metaplex(data: bytes) -> Optional[dict]:
    try:
        off = 1 + 32 + 32
        name, off = _borsh_str(data, off)
        symbol, off = _borsh_str(data, off)
        return {"name": name or None, "symbol": symbol or None}
    except Exception:  # noqa: BLE001
        return None


def metaplex_pda(mint: str) -> str:
    prog = Pubkey.from_string(METAPLEX)
    pda, _ = Pubkey.find_program_address([b"metadata", bytes(prog), bytes(Pubkey.from_string(mint))], prog)
    return str(pda)


def extract_mints(tx: dict) -> list[dict]:
    """InitializeMint(2) instructions (top level and CPI) from a jsonParsed transaction."""
    out = []
    msg = (tx.get("transaction") or {}).get("message") or {}
    ixs = list(msg.get("instructions") or [])
    for inner in ((tx.get("meta") or {}).get("innerInstructions") or []):
        ixs.extend(inner.get("instructions") or [])
    for ix in ixs:
        if ix.get("program") not in ("spl-token", "spl-token-2022"):
            continue
        p = ix.get("parsed")
        if isinstance(p, dict) and p.get("type") in ("initializeMint", "initializeMint2"):
            info = p.get("info") or {}
            if info.get("mint"):
                out.append({"mint": info["mint"], "decimals": info.get("decimals"),
                            "program": ix.get("program"), "authority": info.get("mintAuthority")})
    return out


def fee_payer(tx: dict) -> Optional[str]:
    keys = ((tx.get("transaction") or {}).get("message") or {}).get("accountKeys") or []
    if not keys:
        return None
    k = keys[0]
    return k.get("pubkey") if isinstance(k, dict) else k


class SolanaMonitor(BaseMonitor):
    def __init__(self, cfg: ChainConfig, sink: Sink, db: Database):
        super().__init__(cfg, sink)
        self.db = db
        self.seen_sigs = LRUSet(200_000)
        self.http: Optional[HttpJsonRpc] = None
        self._last_msg_at = time.time()
        self._watch_subs: dict[str, Any] = {}
        self.all_mints = (cfg.mode or "launchpads") == "all_mints"
        self.pending_sigs: dict[str, tuple[float, Optional[dict]]] = {}
        self.confirmed_sigs = LRUSet(200_000)
        self.pumpportal_url = cfg.pumpportal
        self.pumpportal_state = "off"
        self._pp_task: Optional[asyncio.Task] = None
        self.lookup: Optional[HttpJsonRpc] = None
        self._lookup_times: list[float] = []
        self.spl_seen = 0
        self.sweep_every = 15.0                  # seconds between pump.fun replay sweeps
        self._pump_cursor: Optional[str] = None  # newest pump.fun creation signature already checked
        self._pump_cursor_loaded = False
        self.replayed = 0

    def start(self) -> None:
        super().start()
        if self.pumpportal_url and (self._pp_task is None or self._pp_task.done()):
            self._pp_task = asyncio.create_task(self._pumpportal_forever(), name="pumpportal")

    async def stop(self) -> None:
        if self._pp_task:
            self._pp_task.cancel()
            try:
                await self._pp_task
            except BaseException:  # noqa: BLE001
                pass
            self._pp_task = None
        self.pumpportal_state = "off"
        await super().stop()

    def endpoints(self) -> list[tuple[str, str]]:
        # Solana PubSub websockets only serve subscriptions, so each WS is paired with an HTTP URL
        return [("ws", u) for u in self.cfg.wss]

    def _http_url_for(self, idx: int) -> str:
        if not self.cfg.http:
            raise RuntimeError("Solana needs an http endpoint for getTransaction")
        return self.cfg.http[min(idx, len(self.cfg.http) - 1)]

    async def session(self, mode: str, url: str) -> None:
        idx = self.cfg.wss.index(url) if url in self.cfg.wss else 0
        ws = WsJsonRpc(url)
        http = HttpJsonRpc(self._http_url_for(idx))
        await http.connect()
        await ws.connect()
        self.http = http
        try:
            slot = await http.request("getSlot", [{"commitment": "processed"}])
            self.status.last_block = slot
            if not self.all_mints:
                return await self._session_launchpads(ws)
            sig_q: asyncio.Queue = asyncio.Queue(maxsize=20_000)
            self._last_msg_at = time.time()

            def on_logs(res: dict) -> None:
                self._last_msg_at = time.time()
                ctx = (res or {}).get("context") or {}
                if ctx.get("slot"):
                    self.status.last_block = max(self.status.last_block or 0, ctx["slot"])
                    self.status.last_update = time.time()
                v = (res or {}).get("value") or {}
                if v.get("err") is not None:
                    return
                logs = v.get("logs") or []
                if not any("Instruction: InitializeMint" in line for line in logs):
                    return
                sig = v.get("signature")
                if not sig or sig in self.seen_sigs:
                    return
                self.seen_sigs.add(sig)
                fast = None
                for line in logs:
                    if line.startswith("Program data: "):
                        fast = decode_pump_create(line[len("Program data: "):])
                        if fast:
                            break
                try:
                    sig_q.put_nowait((sig, fast, time.time()))
                except asyncio.QueueFull:
                    pass

            for prog in (TOKEN_PROGRAM, TOKEN_2022):
                await ws.subscribe("logsSubscribe", [{"mentions": [prog]}, {"commitment": "processed"}], on_logs)
            self.mark_online()
            self._watch_subs = {}
            async with asyncio.TaskGroup() as tg:
                for _ in range(max(1, self.cfg.workers)):
                    tg.create_task(self._worker(sig_q))
                tg.create_task(self._watchdog(ws))
                tg.create_task(self._watch_sync(ws))
        finally:
            self.http = None
            await ws.close()
            await http.close()

    # ------------------------------------------------ launchpads (free-tier) mode
    async def _session_launchpads(self, ws: WsJsonRpc) -> None:
        q: asyncio.Queue = asyncio.Queue(maxsize=20_000)
        self._last_msg_at = time.time()

        def make_handler(confirmed: bool):
            def on_logs(res: dict) -> None:
                self._last_msg_at = time.time()
                ctx = (res or {}).get("context") or {}
                if ctx.get("slot"):
                    self.status.last_block = max(self.status.last_block or 0, ctx["slot"])
                    self.status.last_update = time.time()
                v = (res or {}).get("value") or {}
                sig = v.get("signature")
                if not sig or v.get("err") is not None:
                    return
                if confirmed:
                    if sig in self.confirmed_sigs:
                        return
                    self.confirmed_sigs.add(sig)
                elif sig in self.seen_sigs:
                    return
                else:
                    self.seen_sigs.add(sig)
                fast = None
                for line in v.get("logs") or []:
                    if line.startswith("Program data: "):
                        fast = decode_pump_create(line[len("Program data: "):])
                        if fast:
                            break
                try:
                    q.put_nowait(("confirmed" if confirmed else "processed", sig, fast, time.time(), ctx.get("slot")))
                except asyncio.QueueFull:
                    pass
            return on_logs

        spl_q: asyncio.Queue = asyncio.Queue(maxsize=5_000)

        def on_metadata_logs(res: dict) -> None:
            self._last_msg_at = time.time()
            v = (res or {}).get("value") or {}
            sig = v.get("signature")
            logs = v.get("logs") or []
            if not sig or v.get("err") is not None or sig in self.seen_sigs:
                return
            if any(PUMP_PROGRAM in line for line in logs):
                return                       # pump.fun creations are decoded by the fast path
            if not any(("Create" in line) and ("Metadata" in line or "IX: Create" in line or "Instruction: Create" in line)
                       for line in logs):
                return
            self.seen_sigs.add(sig)
            if not self.sink.wants_lookups():
                return                       # nothing on the watchlist: don't spend RPC calls
            try:
                spl_q.put_nowait((sig, time.time()))
            except asyncio.QueueFull:
                pass

        await ws.subscribe("logsSubscribe", [{"mentions": [PUMP_MINT_AUTHORITY]}, {"commitment": "processed"}], make_handler(False))
        await ws.subscribe("logsSubscribe", [{"mentions": [PUMP_MINT_AUTHORITY]}, {"commitment": "confirmed"}], make_handler(True))
        if self.cfg.detect_spl_creations:
            await ws.subscribe("logsSubscribe", [{"mentions": [METAPLEX]}, {"commitment": "confirmed"}], on_metadata_logs)
        self.mark_online()
        self._watch_subs = {}
        lookup_url = self.cfg.lookup_http or (self.cfg.http[-1] if self.cfg.http else "")
        self.lookup = HttpJsonRpc(lookup_url) if lookup_url and lookup_url != getattr(self.http, "url", None) else None
        if self.lookup:
            await self.lookup.connect()
        try:
            async with asyncio.TaskGroup() as tg:
                for _ in range(2 if self.cfg.detect_spl_creations else 0):
                    tg.create_task(self._spl_worker(spl_q))
                for _ in range(max(1, min(self.cfg.workers, 4))):
                    tg.create_task(self._lp_worker(q))
                tg.create_task(self._watchdog(ws))
                tg.create_task(self._watch_sync(ws))
                tg.create_task(self._drop_ticker())
                tg.create_task(self._pump_sweeper())
        finally:
            if self.lookup:
                await self.lookup.close()
                self.lookup = None

    # ------------------------------------------------ SPL / other-launchpad creations
    async def _lookup_call(self, method: str, params: list):
        """Lookup endpoint first (keeps paid/free-tier credits for the main endpoint), main endpoint as backup."""
        now = time.time()
        self._lookup_times = [t for t in self._lookup_times if now - t < 1.0]
        if len(self._lookup_times) >= 8:                # stay under public-endpoint rate limits
            await asyncio.sleep(1.0 - (now - self._lookup_times[0]))
        self._lookup_times.append(time.time())
        last: Exception = RuntimeError("no endpoint")
        for client in (self.lookup, self.http):
            if client is None:
                continue
            try:
                return await client.request(method, params)
            except Exception as e:  # noqa: BLE001
                last = e
        raise last

    async def _spl_worker(self, q: asyncio.Queue) -> None:
        while True:
            sig, seen_at = await q.get()
            try:
                await self._handle_spl(sig, seen_at)
            except ConnectionLost:
                raise
            except Exception as e:  # noqa: BLE001
                self.log.debug("spl lookup failed for %s: %s", sig, e)

    async def _handle_spl(self, sig: str, seen_at: float) -> None:
        params = [sig, {"encoding": "jsonParsed", "maxSupportedTransactionVersion": 0, "commitment": "confirmed"}]
        tx = None
        for d in (0.0, 0.5, 1.0, 2.0, 4.0):
            await asyncio.sleep(d)
            tx = await self._lookup_call("getTransaction", params)
            if tx:
                break
        if not tx:
            return
        msg = (tx.get("transaction") or {}).get("message") or {}
        keys = [k.get("pubkey") if isinstance(k, dict) else k for k in msg.get("accountKeys") or []]
        ixs = list(msg.get("instructions") or [])
        for inner in ((tx.get("meta") or {}).get("innerInstructions") or []):
            ixs.extend(inner.get("instructions") or [])
        mints: dict[str, dict] = {m["mint"]: m for m in extract_mints(tx)}
        for ix in ixs:                                   # Metaplex instruction: find the mint whose PDA is account 0
            if ix.get("programId") != METAPLEX or not ix.get("accounts"):
                continue
            accts = ix["accounts"]
            for cand in accts[1:4]:
                try:
                    if metaplex_pda(cand) == accts[0]:
                        mints.setdefault(cand, {"mint": cand, "decimals": None, "program": None})
                        break
                except Exception:  # noqa: BLE001
                    continue
        if not mints:
            return
        reg = registry(self.cfg)
        launchpad = next((k for k in keys if k in reg), None)
        payer = fee_payer(tx)
        for mint, m in mints.items():
            meta = await self._metadata(mint, m.get("program"), lookup=True)
            decimals = m.get("decimals") if m.get("decimals") is not None else meta.get("decimals")
            if self.cfg.skip_nft_mints and decimals == 0:
                continue
            self.spl_seen += 1
            self.status.detected += 1
            prog = m.get("program") or meta.get("program")
            await self.sink.on_deployment(Deployment(
                chain=self.cfg.key, address=mint, tx_hash=sig, deployer=payer, stage=Stage.CONFIRMED,
                block_number=tx.get("slot"), timestamp=tx.get("blockTime") or int(seen_at),
                name=meta.get("name"), symbol=meta.get("symbol"), decimals=decimals, total_supply=meta.get("supply"),
                is_token=True, source="factory" if launchpad else ("token-2022" if prog == "spl-token-2022" else "spl"),
                factory=launchpad, confirm_note=CONFIRM_NOTE))

    async def _lp_worker(self, q: asyncio.Queue) -> None:
        while True:
            kind, sig, fast, seen_at, slot = await q.get()
            try:
                if kind == "processed":
                    self.pending_sigs[sig] = (seen_at, fast)
                    if fast:
                        self.status.detected += 1
                        await self.sink.on_deployment(Deployment(
                            chain=self.cfg.key, address=fast["mint"], tx_hash=sig, deployer=fast["user"],
                            stage=Stage.INCLUDED, block_number=slot, timestamp=int(seen_at), name=fast["name"],
                            symbol=fast["symbol"], decimals=6, is_token=True, source="pump.fun", factory=PUMP_PROGRAM,
                            confirm_note="processed by leader, not yet voted on"))
                    continue
                # confirmed
                prev = self.pending_sigs.pop(sig, None)
                fast = fast or (prev[1] if prev else None)
                if fast:
                    if prev is None:
                        self.status.detected += 1     # missed the processed notification
                    await self.sink.on_deployment(Deployment(
                        chain=self.cfg.key, address=fast["mint"], tx_hash=sig, deployer=fast["user"],
                        stage=Stage.CONFIRMED, block_number=slot, timestamp=int(prev[0] if prev else seen_at),
                        name=fast["name"], symbol=fast["symbol"], decimals=6, is_token=True, source="pump.fun",
                        factory=PUMP_PROGRAM, confirm_note=CONFIRM_NOTE))
                else:
                    # event layout not recognised: fall back to one getTransaction call
                    await self._handle(sig, None, seen_at)
            except ConnectionLost:
                raise
            except Exception as e:  # noqa: BLE001
                self.log.warning("failed to handle %s: %s", sig, e)

    async def _drop_ticker(self) -> None:
        while True:
            await asyncio.sleep(5)
            now = time.time()
            for sig, (seen, fast) in list(self.pending_sigs.items()):
                if now - seen > 90:
                    self.pending_sigs.pop(sig, None)
                    if fast:
                        await self.sink.on_deployment(Deployment(
                            chain=self.cfg.key, address=fast["mint"], tx_hash=sig, deployer=fast["user"],
                            stage=Stage.DROPPED, confirm_note="never reached confirmed commitment (dropped fork)"))

    # ------------------------------------------------ replay of missed pump.fun creations
    async def _pump_sweeper(self) -> None:
        """Safety net for the live stream: WebSocket notifications can be lost (reconnects, dropped
        subscriptions, restarts). Every pump.fun creation transaction mentions the mint-authority account,
        so listing that account's signatures since the last check finds every creation that the live
        stream missed; those are fetched and alerted. The position is saved, so restarts replay too."""
        while True:
            try:
                await self._sweep_pump()
            except ConnectionLost:
                raise
            except Exception as e:  # noqa: BLE001
                self.log.warning("pump.fun replay sweep failed: %s (will retry)", e)
            await asyncio.sleep(self.sweep_every)

    async def _sweep_pump(self, max_pages: int = 3, max_replay: int = 400) -> None:
        if self.http is None:
            return
        if not self._pump_cursor_loaded:
            self._pump_cursor = (await self.db.get_settings()).get("cursor_solana_pump") or None
            self._pump_cursor_loaded = True
        until, before, newest, missed = self._pump_cursor, None, None, []
        for _ in range(max_pages):
            opts: dict = {"limit": 1000, "commitment": "confirmed"}
            if until:
                opts["until"] = until
            if before:
                opts["before"] = before
            res = await self.http.request("getSignaturesForAddress", [PUMP_MINT_AUTHORITY, opts]) or []
            if not res:
                break
            newest = newest or res[0].get("signature")
            for r in res:
                sig = r.get("signature")
                if sig and r.get("err") is None and sig not in self.confirmed_sigs and sig not in self.pending_sigs:
                    missed.append(sig)
            if not until or len(res) < 1000:
                break                     # very first start: just remember where we are
            before = res[-1].get("signature")
        if not until:
            missed = []
        for sig in list(reversed(missed))[-max_replay:]:     # oldest first, newest kept if capped
            await self._replay_pump_sig(sig)
        if newest and newest != self._pump_cursor:
            self._pump_cursor = newest
            await self.db.set_setting("cursor_solana_pump", newest)

    async def _replay_pump_sig(self, sig: str) -> None:
        if self.http is None or sig in self.confirmed_sigs:
            return
        params = [sig, {"encoding": "json", "maxSupportedTransactionVersion": 0, "commitment": "confirmed"}]
        tx = None
        for _ in range(3):
            try:
                tx = await self.http.request("getTransaction", params)
                break
            except RpcError as e:
                if e.code == 429:
                    await asyncio.sleep(1.0)
                    continue
                raise
        if not tx:
            return
        self.confirmed_sigs.add(sig)
        fast = None
        for line in ((tx.get("meta") or {}).get("logMessages") or []):
            if line.startswith("Program data: "):
                fast = decode_pump_create(line[len("Program data: "):])
                if fast:
                    break
        if not fast:
            return
        self.replayed += 1
        self.status.detected += 1
        await self.sink.on_deployment(Deployment(
            chain=self.cfg.key, address=fast["mint"], tx_hash=sig, deployer=fast["user"], stage=Stage.CONFIRMED,
            block_number=tx.get("slot"), timestamp=tx.get("blockTime") or int(time.time()), name=fast["name"],
            symbol=fast["symbol"], decimals=6, is_token=True, source="pump.fun", factory=PUMP_PROGRAM,
            confirm_note=CONFIRM_NOTE + " · recovered by replay"))

    # ------------------------------------------------------- PumpPortal feed
    async def _pumpportal_forever(self) -> None:
        import json as _json
        import websockets as _ws
        backoff = 1.0
        while True:
            try:
                self.pumpportal_state = "connecting"
                async with _ws.connect(self.pumpportal_url, open_timeout=15, ping_interval=20, max_size=8 * 1024 * 1024) as conn:
                    await conn.send(_json.dumps({"method": "subscribeNewToken"}))
                    self.pumpportal_state = "connected"
                    backoff = 1.0
                    async for raw in conn:
                        try:
                            m = _json.loads(raw)
                        except ValueError:
                            continue
                        if not isinstance(m, dict) or m.get("txType") != "create" or not m.get("mint"):
                            continue
                        sig = m.get("signature") or ""
                        self.status.last_update = time.time()
                        bonk = str(m.get("pool") or "").lower() == "bonk"
                        await self.sink.on_deployment(Deployment(
                            chain=self.cfg.key, address=m["mint"], tx_hash=sig, deployer=m.get("traderPublicKey"),
                            stage=Stage.INCLUDED, timestamp=int(time.time()), name=(m.get("name") or None),
                            symbol=(m.get("symbol") or None), decimals=6, is_token=True,
                            source="factory" if bonk else "pump.fun", factory=LAUNCHLAB_PROGRAM if bonk else PUMP_PROGRAM,
                            confirm_note="reported by PumpPortal, awaiting confirmation"))
                raise ConnectionLost("PumpPortal closed the connection")
            except asyncio.CancelledError:
                raise
            except Exception as e:  # noqa: BLE001
                self.pumpportal_state = f"reconnecting ({type(e).__name__})"
                await self.sink.on_error(self.cfg.key, f"[PumpPortal] {type(e).__name__}: {e}"[:300])
                await asyncio.sleep(backoff)
                backoff = min(backoff * 2, 60.0)

    async def _watchdog(self, ws: WsJsonRpc) -> None:
        while True:
            try:
                await asyncio.wait_for(ws.closed.wait(), timeout=2)
                raise ConnectionLost(ws.close_reason or "websocket closed")
            except asyncio.TimeoutError:
                pass
            if time.time() - self._last_msg_at > self.cfg.stall_seconds:
                raise StallError(f"no log notifications for {self.cfg.stall_seconds:.0f}s")
            self.mark_online()

    # -------------------------------------------------------------- workers
    async def _worker(self, q: asyncio.Queue) -> None:
        while True:
            sig, fast, seen_at = await q.get()
            try:
                await self._handle(sig, fast, seen_at)
            except ConnectionLost:
                raise
            except Exception as e:  # noqa: BLE001
                self.log.warning("failed to resolve %s: %s", sig, e)

    async def _handle(self, sig: str, fast: Optional[dict], seen_at: float) -> None:
        if fast:
            dep = Deployment(chain=self.cfg.key, address=fast["mint"], tx_hash=sig, deployer=fast["user"],
                             stage=Stage.INCLUDED, timestamp=int(seen_at), name=fast["name"], symbol=fast["symbol"],
                             decimals=6, is_token=True, source="pump.fun", factory=PUMP_PROGRAM,
                             confirm_note="processed by leader, not yet voted on")
            self.status.detected += 1
            await self.sink.on_deployment(dep)

        tx = await self._get_tx(sig)
        if tx is None:
            if fast:
                await self.sink.on_deployment(Deployment(
                    chain=self.cfg.key, address=fast["mint"], tx_hash=sig, deployer=fast["user"], stage=Stage.DROPPED,
                    confirm_note="transaction never reached confirmed commitment (dropped fork)"))
            return
        block_time = tx.get("blockTime")
        if block_time:
            self.status.record_latency(time.time() - block_time)
        payer = fee_payer(tx)
        for m in extract_mints(tx):
            if fast and m["mint"] == fast["mint"]:
                await self.sink.on_deployment(Deployment(
                    chain=self.cfg.key, address=m["mint"], tx_hash=sig, deployer=fast["user"], stage=Stage.CONFIRMED,
                    block_number=tx.get("slot"), timestamp=block_time, confirm_note=CONFIRM_NOTE))
                continue
            if self.cfg.skip_nft_mints and m.get("decimals") == 0:
                continue
            meta = await self._metadata(m["mint"], m.get("program"))
            if not fast:
                self.status.detected += 1
            dep = Deployment(chain=self.cfg.key, address=m["mint"], tx_hash=sig, deployer=payer, stage=Stage.CONFIRMED,
                             block_number=tx.get("slot"), timestamp=block_time, name=meta.get("name"),
                             symbol=meta.get("symbol"), decimals=m.get("decimals"), total_supply=meta.get("supply"),
                             is_token=True, source="spl" if m.get("program") == "spl-token" else "token-2022",
                             confirm_note=CONFIRM_NOTE)
            await self.sink.on_deployment(dep)
            if not dep.has_metadata:
                asyncio.create_task(self._retry_metadata(dep, m.get("program")))

    async def _get_tx(self, sig: str) -> Optional[dict]:
        params = [sig, {"encoding": "jsonParsed", "maxSupportedTransactionVersion": 0, "commitment": "confirmed"}]
        delays = [0.25] * 24 + [2.0] * 25        # ~6 s fast, then up to ~56 s total
        for d in delays:
            if self.http is None:
                raise ConnectionLost("http client closed")
            try:
                tx = await self.http.request("getTransaction", params)
            except RpcError as e:
                if e.code == 429:
                    await asyncio.sleep(1.0)
                    continue
                raise
            if tx:
                return tx
            await asyncio.sleep(d)
        return None

    async def _metadata(self, mint: str, program: Optional[str], lookup: bool = False) -> dict:
        out: dict = {}
        if self.http is None and not (lookup and self.lookup):
            return out
        try:
            pda = metaplex_pda(mint)
            if lookup:
                call = self._lookup_call
            else:
                call = self.http.request
            res = await asyncio.wait_for(asyncio.gather(
                call("getAccountInfo", [pda, {"encoding": "base64", "commitment": "confirmed"}]),
                call("getAccountInfo", [mint, {"encoding": "jsonParsed", "commitment": "confirmed"}]),
                return_exceptions=True), timeout=4.0 if lookup else 2.0)
        except (asyncio.TimeoutError, Exception):  # noqa: BLE001
            return out
        mp, mi = res
        if isinstance(mp, dict) and mp.get("value"):
            try:
                parsed = parse_metaplex(base64.b64decode(mp["value"]["data"][0]))
                if parsed:
                    out.update({k: v for k, v in parsed.items() if v})
            except Exception:  # noqa: BLE001
                pass
        if isinstance(mi, dict) and mi.get("value"):
            info = (((mi["value"].get("data") or {}).get("parsed") or {}).get("info")) or {}
            try:
                out["supply"] = format_supply(int(info.get("supply", "0")), info.get("decimals"))
            except (TypeError, ValueError):
                pass
            if info.get("decimals") is not None:
                out["decimals"] = info.get("decimals")
            out["program"] = (((mi["value"].get("data") or {}).get("program")) or None)
            for ext in info.get("extensions") or []:
                if ext.get("extension") == "tokenMetadata":
                    st = ext.get("state") or {}
                    out.setdefault("name", st.get("name") or None)
                    out.setdefault("symbol", st.get("symbol") or None)
        return out

    async def _retry_metadata(self, dep: Deployment, program: Optional[str]) -> None:
        for delay in (3, 15, 60):
            await asyncio.sleep(delay)
            meta = await self._metadata(dep.address, program)
            if meta.get("name") or meta.get("symbol"):
                await self.sink.on_deployment(Deployment(
                    chain=dep.chain, address=dep.address, tx_hash=dep.tx_hash, deployer=dep.deployer, stage=dep.stage,
                    name=meta.get("name"), symbol=meta.get("symbol"), total_supply=meta.get("supply"), is_token=True))
                return

    # ------------------------------------------------------- watched mints
    async def _watch_sync(self, ws: WsJsonRpc) -> None:
        while True:
            want = {a for a in self.sink.watched_addresses(self.cfg.key) if not a.startswith("0x")}
            for mint in want - set(self._watch_subs):
                def handler(res: dict, mint=mint) -> None:
                    v = (res or {}).get("value") or {}
                    if v.get("err") is None and v.get("signature"):
                        asyncio.get_running_loop().create_task(self.sink.on_activity(ActivityEvent(
                            chain=self.cfg.key, address=mint, tx_hash=v["signature"], kind="tx",
                            block_number=((res or {}).get("context") or {}).get("slot"))))
                try:
                    self._watch_subs[mint] = await ws.subscribe(
                        "logsSubscribe", [{"mentions": [mint]}, {"commitment": "confirmed"}], handler)
                except RpcError as e:
                    await self.sink.on_error(self.cfg.key, f"cannot watch {mint}: {e}")
                    self._watch_subs[mint] = None
            for mint in set(self._watch_subs) - want:
                sid = self._watch_subs.pop(mint)
                if sid is not None:
                    try:
                        await ws.request("logsUnsubscribe", [sid])
                    except Exception:  # noqa: BLE001
                        pass
            await asyncio.sleep(5)
