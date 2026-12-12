"""EVM chain monitor (BSC, Ethereum, Robinhood Chain, Core, and any future EVM chain).

Two modes:
  lean (default)  Free-tier friendly. A WebSocket `logs` subscription pushes every
                  Transfer(from = 0x0) event; a contract that mints for the first time and had
                  no code one block earlier was created in that block. Nearly every token mints
                  its supply at creation, so this catches direct deploys and factory/launchpad
                  tokens with ~0 RPC calls per block (a few calls per *new token* only).
  full            Fetch every block and receipt as well: also catches contracts that never
                  mint (non-token contracts) and supports internal-CREATE tracing. Heavy.

Detection paths, in order of speed:
  1. PENDING   newPendingTransactions (full tx objects) with to == null -> predicted CREATE address
  2. INCLUDED  newHeads -> full block: txs with to == null + successful receipt (direct deploys)
               + eth_getLogs Transfer(from=0x0) by contracts that did not exist one block earlier
                 (factory / launchpad tokens)
               + optional debug_traceBlockByNumber callTracer for every internal CREATE/CREATE2
  3. CONFIRMED depth N or block tag (safe / finalized), with a block-hash check for reorgs
"""
from __future__ import annotations

import asyncio
import collections
import time
from typing import Any, Optional

from ..config import ChainConfig
from ..db import Database
from ..evmutil import (SEL_DECIMALS, SEL_NAME, SEL_SYMBOL, SEL_TOTAL_SUPPLY, TRANSFER_TOPIC, ZERO_TOPIC,
                       create_address, decode_abi_string, decode_uint, format_supply, hex_to_int)
from ..launchpads import registry
from ..models import ActivityEvent, Deployment, Stage
from ..rpc import ConnectionLost, HttpJsonRpc, RpcError, WsJsonRpc, gather_calls
from .base import BaseMonitor, Sink, StallError

LP_SYMBOLS = {"UNI-V2", "CAKE-LP", "SLP", "UNI-V3-POS", "PCS-V3-POS", "BLP", "APE-LP", "SPIRIT-LP", "JLP"}
MAX_RANGE = 20


class LRUSet:
    def __init__(self, maxlen: int):
        self.maxlen = maxlen
        self._d: collections.OrderedDict[str, None] = collections.OrderedDict()

    def __contains__(self, k: str) -> bool:
        if k in self._d:
            self._d.move_to_end(k)
            return True
        return False

    def add(self, k: str) -> None:
        self._d[k] = None
        self._d.move_to_end(k)
        if len(self._d) > self.maxlen:
            self._d.popitem(last=False)

    def __len__(self) -> int:
        return len(self._d)


def parse_confirm(rule: str) -> tuple[str, Any]:
    kind, _, val = rule.partition(":")
    if kind == "depth":
        return "depth", max(1, int(val or 1))
    if kind == "tag":
        return "tag", val or "finalized"
    return "depth", 1


class EvmMonitor(BaseMonitor):
    def __init__(self, cfg: ChainConfig, sink: Sink, db: Database):
        super().__init__(cfg, sink)
        self.db = db
        self.rpc: Any = None
        self.known = LRUSet(300_000)          # addresses already handled (pre-existing, or new and emitted)
        self._inflight: set[str] = set()      # addresses being resolved right now (WS worker vs. sweeper)
        self.swept_to: Optional[int] = None   # lean mode: every block up to here was re-checked with eth_getLogs
        self.sweep_every: Optional[float] = None
        self.sweep_lag: Optional[int] = None
        self.seen_pending = LRUSet(200_000)   # pending tx hashes already handled
        self.pending_preds: dict[str, tuple[float, str]] = {}   # predicted address -> (seen_at, tx)
        self.awaiting: dict[str, Deployment] = {}               # INCLUDED, waiting for confirmation
        self.block_hashes: collections.OrderedDict[int, str] = collections.OrderedDict()
        self.last_enqueued: Optional[int] = None
        self.last_done: Optional[int] = None
        self._last_cursor_save = 0.0
        self._last_confirm_check = 0.0
        self._last_head_at = time.time()
        self.confirm_mode, self.confirm_value = parse_confirm(cfg.confirm)
        self.trace_enabled = cfg.trace_internal_creates
        self.getcode_historical_ok = True
        self.lean = (cfg.mode or "lean") == "lean"
        self.head_info: collections.OrderedDict[int, tuple[str, Optional[int]]] = collections.OrderedDict()
        self._watch_sub: Any = None
        self._watch_set: frozenset = frozenset()

    # ------------------------------------------------------------------ session
    async def session(self, mode: str, url: str) -> None:
        rpc = WsJsonRpc(url) if mode == "ws" else HttpJsonRpc(url)
        await rpc.connect()
        try:
            cid = hex_to_int(await rpc.request("eth_chainId"))
            if self.cfg.chain_id and cid != self.cfg.chain_id:
                raise RuntimeError(f"endpoint reports chain id {cid}, expected {self.cfg.chain_id}")
            self.rpc = rpc
            head = hex_to_int(await rpc.request("eth_blockNumber"))
            await self._init_cursor(head)
            self.status.last_block = head
            self.mark_online()
            self._last_head_at = time.time()
            if mode == "ws":
                await self._ws_session(rpc, head)
            else:
                await self._poll_session(rpc)
        finally:
            self.rpc = None
            await rpc.close()

    @property
    def catchup_limit(self) -> int:
        """How far back to replay after a disconnect or restart. Lean mode replays with cheap eth_getLogs
        calls, so it always covers at least an hour of blocks (restarts and updates must not lose tokens)."""
        if not self.lean:
            return self.cfg.max_catchup_blocks
        return max(self.cfg.max_catchup_blocks, min(20_000, int(3600 / max(self.cfg.block_time, 0.1))))

    async def _init_cursor(self, head: int) -> None:
        if self.last_enqueued is None:
            saved = await self.db.get_cursor(self.cfg.key)
            if saved is not None and 0 <= head - saved <= self.catchup_limit:
                self.last_enqueued = saved
                self.log.info("resuming from block %s (head %s)", saved, head)
            else:
                self.last_enqueued = head - 1
        else:
            if self.lean and self.swept_to is not None:
                self.last_enqueued = min(self.last_enqueued, self.swept_to)   # replay from the last verified block
            if head - self.last_enqueued > self.catchup_limit:
                self.log.warning("gap of %s blocks is larger than the catch-up limit, skipping ahead",
                                 head - self.last_enqueued)
                self.last_enqueued = head - self.catchup_limit
        self.last_done = self.last_enqueued

    async def _ws_session(self, rpc: WsJsonRpc, head: int) -> None:
        if self.lean:
            return await self._ws_session_lean(rpc, head)
        ranges: asyncio.Queue = asyncio.Queue()
        pend_q: asyncio.Queue = asyncio.Queue(maxsize=20_000)

        def on_head(h: dict) -> None:
            n = hex_to_int(h.get("number"))
            if n is None:
                return
            self._last_head_at = time.time()
            self.status.last_block = max(self.status.last_block or 0, n)
            self.status.last_update = time.time()
            prev = self.block_hashes.get(n)
            if prev and prev != h.get("hash"):           # reorg at an already-processed height
                ranges.put_nowait((n, n))
            if n > self.last_enqueued:
                start = self.last_enqueued + 1
                while start <= n:
                    end = min(n, start + MAX_RANGE - 1)
                    ranges.put_nowait((start, end))
                    start = end + 1
                self.last_enqueued = n

        def on_pending(tx) -> None:
            try:
                pend_q.put_nowait(tx)
            except asyncio.QueueFull:
                pass

        await rpc.subscribe("eth_subscribe", ["newHeads"], on_head)
        if self.cfg.pending:
            try:
                await rpc.subscribe("eth_subscribe", ["newPendingTransactions", True], on_pending)
                self.status.pending_supported = True
            except (RpcError, asyncio.TimeoutError) as e:
                self.status.pending_supported = False
                self.log.info("pending transactions not available on this endpoint: %s", e)
        # catch up anything between the saved cursor and the current head
        on_head({"number": hex(head)})

        async with asyncio.TaskGroup() as tg:
            tg.create_task(self._range_worker(ranges))
            tg.create_task(self._pending_worker(pend_q))
            tg.create_task(self._watchdog(rpc))
            tg.create_task(self._confirm_ticker())

    def _record_head(self, h: dict) -> Optional[int]:
        n = hex_to_int(h.get("number"))
        if n is None:
            return None
        self.head_info[n] = (h.get("hash"), hex_to_int(h.get("timestamp")))
        self.head_info.move_to_end(n)
        while len(self.head_info) > 512:
            self.head_info.popitem(last=False)
        self._remember_hash(n, h.get("hash"))
        self._last_head_at = time.time()
        self.status.last_block = max(self.status.last_block or 0, n)
        self.status.last_update = time.time()
        return n

    async def _ws_session_lean(self, rpc: WsJsonRpc, head: int) -> None:
        log_q: asyncio.Queue = asyncio.Queue(maxsize=50_000)
        pend_q: asyncio.Queue = asyncio.Queue(maxsize=20_000)
        self._watch_sub, self._watch_set = None, frozenset()

        def on_head(h: dict) -> None:
            n = self._record_head(h)
            if n is not None and n > self.last_enqueued:
                self.last_enqueued = n

        def on_log(lg: dict) -> None:
            if not lg.get("removed"):
                try:
                    log_q.put_nowait(lg)
                except asyncio.QueueFull:
                    pass

        gap_from = self.last_enqueued + 1
        await rpc.subscribe("eth_subscribe", ["newHeads"], on_head)
        await rpc.subscribe("eth_subscribe", ["logs", {"topics": [TRANSFER_TOPIC, ZERO_TOPIC]}], on_log)
        if self.cfg.pending:
            try:
                await rpc.subscribe("eth_subscribe", ["newPendingTransactions", True], lambda tx: pend_q.put_nowait(tx) if not pend_q.full() else None)
                self.status.pending_supported = True
            except (RpcError, asyncio.TimeoutError) as e:
                self.status.pending_supported = False
                self.log.info("pending transactions not available on this endpoint: %s", e)
        # back-fill blocks missed while disconnected or restarting (logs only: cheap)
        await self._sweep_range(gap_from, head)
        self.swept_to = max(self.swept_to or 0, head)
        await self.db.set_cursor(self.cfg.key, self.swept_to)
        self.last_enqueued = max(self.last_enqueued, head)
        self.last_done = self.last_enqueued
        async with asyncio.TaskGroup() as tg:
            tg.create_task(self._log_worker(log_q))
            tg.create_task(self._sweeper())
            tg.create_task(self._pending_worker(pend_q))
            tg.create_task(self._watchdog(rpc))
            tg.create_task(self._lean_ticker())
            tg.create_task(self._watch_sync(rpc))

    async def _log_worker(self, q: asyncio.Queue) -> None:
        while True:
            batch = [await q.get()]
            await asyncio.sleep(0.03)          # let logs of the same block arrive, then resolve together
            while not q.empty() and len(batch) < 500:
                batch.append(q.get_nowait())
            try:
                await self._handle_mint_logs(batch, {}, {})
            except ConnectionLost:
                raise
            except Exception as e:  # noqa: BLE001
                # not lost: the sweeper re-reads these blocks with eth_getLogs and retries them
                self.log.warning("could not resolve %s new-token logs now (%s); the block sweep will retry", len(batch), e)

    async def _sweep_range(self, a: int, b: int, activity: bool = True) -> None:
        """eth_getLogs over [a, b] in chunks, halving a chunk the endpoint refuses (too many results)."""
        start, size = a, 100
        while start <= b:
            end = min(b, start + size - 1)
            try:
                await self._process_range_lean(start, end, activity=activity)
            except ConnectionLost:
                raise
            except Exception:
                if size > 1:
                    size = max(1, size // 2)
                    continue
                raise
            start = end + 1
            size = min(100, size * 2)

    async def _sweeper(self) -> None:
        """Safety net for the WebSocket log stream: public endpoints sometimes drop log notifications or
        silently end a subscription while blocks keep coming. Every few seconds the blocks just behind the
        head are re-read with eth_getLogs; tokens already handled are skipped, missed ones are alerted."""
        while True:
            every = self.sweep_every or max(5.0, 4 * self.cfg.block_time)
            # the lag lets load-balanced nodes index a block before it is re-read
            lag = self.sweep_lag if self.sweep_lag is not None else max(2, int(3 / max(self.cfg.block_time, 0.1)))
            await asyncio.sleep(every)
            head = self.status.last_block or 0
            target = head - lag
            if self.swept_to is None or target <= self.swept_to:
                continue
            frm = max(self.swept_to + 1, target - self.catchup_limit)
            try:
                await self._sweep_range(frm, target, activity=False)
            except ConnectionLost:
                raise
            except Exception as e:  # noqa: BLE001
                self.log.warning("block sweep %s-%s failed: %s (will retry)", frm, target, e)
                continue
            self.swept_to = target

    async def _lean_ticker(self) -> None:
        while True:
            await asyncio.sleep(1.0)
            self.mark_online()
            self.last_done = self.last_enqueued
            now = time.time()
            if now - self._last_cursor_save > 5 and self.swept_to is not None:
                self._last_cursor_save = now
                await self.db.set_cursor(self.cfg.key, self.swept_to)   # restart replays from the last verified block
            await self.check_confirmations(self.status.last_block or 0)

    async def _confirm_ticker(self) -> None:
        """Re-check confirmations even when no new block triggers it (full mode)."""
        while True:
            await asyncio.sleep(1.0)
            if time.time() - self._last_confirm_check >= 1.0:
                self._last_confirm_check = time.time()
                await self.check_confirmations(self.status.last_block or 0)

    async def _watch_sync(self, rpc: WsJsonRpc) -> None:
        while True:
            want = frozenset(self.sink.watched_addresses(self.cfg.key))
            if want != self._watch_set:
                if self._watch_sub is not None:
                    try:
                        await rpc.request("eth_unsubscribe", [self._watch_sub])
                    except Exception:  # noqa: BLE001
                        pass
                    self._watch_sub = None
                if want:
                    self._watch_sub = await rpc.subscribe(
                        "eth_subscribe", ["logs", {"address": sorted(want)}],
                        lambda lg: asyncio.get_running_loop().create_task(self.sink.on_activity(self._activity_from_log(lg)))
                        if not lg.get("removed") else None)
                self._watch_set = want
            await asyncio.sleep(5)

    async def _watchdog(self, rpc: WsJsonRpc) -> None:
        while True:
            try:
                await asyncio.wait_for(rpc.closed.wait(), timeout=2)
                raise ConnectionLost(rpc.close_reason or "websocket closed")
            except asyncio.TimeoutError:
                pass
            if time.time() - self._last_head_at > self.cfg.stall_seconds:
                raise StallError(f"no new block for {self.cfg.stall_seconds:.0f}s")

    async def _range_worker(self, ranges: asyncio.Queue) -> None:
        while True:
            a, b = await ranges.get()
            # merge contiguous queued ranges so we never fall behind on fast chains
            while not ranges.empty() and b - a + 1 < MAX_RANGE:
                na, nb = ranges._queue[0]  # noqa: SLF001 - peek
                if na == b + 1 and nb - a + 1 <= MAX_RANGE:
                    ranges.get_nowait()
                    b = nb
                else:
                    break
            await self.process_range(a, b)
            await self._after_range(b)

    async def _poll_session(self, rpc: HttpJsonRpc) -> None:
        last_change = time.time()
        while True:
            t0 = time.time()
            try:
                head = hex_to_int(await rpc.request("eth_blockNumber"))
            except RpcError as e:
                if e.code == 429:
                    self.status.last_error = "rate limited by RPC (HTTP 429)"
                    await asyncio.sleep(1.0)
                    continue
                raise
            self.status.last_update = time.time()
            if head > self.last_enqueued:
                last_change = time.time()
                self.status.last_block = head
                start = self.last_enqueued + 1
                self.last_enqueued = head
                while start <= head:
                    end = min(head, start + MAX_RANGE - 1)
                    await self.process_range(start, end)
                    await self._after_range(end)
                    start = end + 1
                self._last_head_at = time.time()
                self.mark_online()
            else:
                await self.check_confirmations(head)
            if time.time() - last_change > self.cfg.stall_seconds:
                raise StallError(f"block number stuck at {head} for {self.cfg.stall_seconds:.0f}s")
            await asyncio.sleep(max(0.0, self.cfg.poll_interval - (time.time() - t0)))

    async def _after_range(self, b: int) -> None:
        self.last_done = max(self.last_done or b, b)
        self.mark_online()
        now = time.time()
        if now - self._last_cursor_save > 5:
            self._last_cursor_save = now
            await self.db.set_cursor(self.cfg.key, self.last_done)
        if now - self._last_confirm_check >= min(1.0, self.cfg.block_time):
            self._last_confirm_check = now
            await self.check_confirmations(self.status.last_block or b)

    # ----------------------------------------------------------------- blocks
    async def _call_retry(self, calls: list[tuple[str, list]], attempts: int = 5) -> list[Any]:
        """Run calls; retry the ones that error or return null (load-balanced nodes lag a little)."""
        results: list[Any] = [None] * len(calls)
        todo = list(range(len(calls)))
        for attempt in range(attempts):
            res = await gather_calls(self.rpc, [calls[i] for i in todo])
            nxt = []
            for i, r in zip(todo, res):
                if isinstance(r, ConnectionLost):
                    raise r
                if r is None or isinstance(r, Exception):
                    nxt.append(i)
                    results[i] = r
                else:
                    results[i] = r
            todo = nxt
            if not todo:
                break
            await asyncio.sleep(0.15 * (attempt + 1))
        return results

    async def process_range(self, a: int, b: int) -> None:
        if self.lean:
            return await self._process_range_lean(a, b)
        nums = list(range(a, b + 1))
        calls: list[tuple[str, list]] = [("eth_getBlockByNumber", [hex(n), True]) for n in nums]
        flt = {"fromBlock": hex(a), "toBlock": hex(b)}
        log_idx = watch_idx = None
        if self.cfg.detect_factory_tokens:
            log_idx = len(calls)
            calls.append(("eth_getLogs", [{**flt, "topics": [TRANSFER_TOPIC, ZERO_TOPIC]}]))
        watched = sorted(self.sink.watched_addresses(self.cfg.key))
        if watched:
            watch_idx = len(calls)
            calls.append(("eth_getLogs", [{**flt, "address": watched}]))
        res = await self._call_retry(calls)

        blocks: dict[int, dict] = {}
        txs: dict[str, dict] = {}
        for n, blk in zip(nums, res[: len(nums)]):
            if not isinstance(blk, dict):
                raise RpcError(f"block {n} unavailable: {blk}")
            blocks[n] = blk
            self._remember_hash(n, blk.get("hash"))
            for tx in blk.get("transactions") or []:
                if isinstance(tx, dict):
                    txs[tx["hash"]] = tx

        candidates: dict[str, dict] = {}

        # 1) direct deployments: to == null
        creations = [tx for tx in txs.values() if not tx.get("to")]
        if creations:
            receipts = await self._call_retry([("eth_getTransactionReceipt", [tx["hash"]]) for tx in creations])
            for tx, rc in zip(creations, receipts):
                if not isinstance(rc, dict) or hex_to_int(rc.get("status")) != 1 or not rc.get("contractAddress"):
                    continue
                addr = rc["contractAddress"].lower()
                self.known.add(addr)
                candidates[addr] = {"tx": tx, "block": hex_to_int(tx["blockNumber"]), "source": "direct", "factory": None}

        # 2) factory deployments via first-mint heuristic
        if log_idx is not None and isinstance(res[log_idx], list):
            first_log: dict[str, dict] = {}
            for lg in res[log_idx]:
                addr = lg["address"].lower()
                if addr in candidates or addr in self.known or addr in first_log:
                    continue
                first_log[addr] = lg
            if first_log:
                await self._resolve_new_contracts(first_log, txs, candidates)

        # 3) optional full traces
        if self.trace_enabled:
            await self._trace_creates(nums, txs, candidates)

        # 4) watched token activity
        if watch_idx is not None and isinstance(res[watch_idx], list):
            for lg in res[watch_idx]:
                await self.sink.on_activity(self._activity_from_log(lg))

        if candidates:
            await asyncio.gather(*(self._emit(addr, c, blocks) for addr, c in candidates.items()))

    async def _process_range_lean(self, a: int, b: int, activity: bool = True) -> None:
        flt = {"fromBlock": hex(a), "toBlock": hex(b)}
        calls: list[tuple[str, list]] = [("eth_getLogs", [{**flt, "topics": [TRANSFER_TOPIC, ZERO_TOPIC]}])]
        watched = sorted(self.sink.watched_addresses(self.cfg.key)) if activity else []
        if watched:
            calls.append(("eth_getLogs", [{**flt, "address": watched}]))
        res = await self._call_retry(calls, attempts=3)
        if not isinstance(res[0], list):
            raise RpcError(f"eth_getLogs {a}-{b} failed: {res[0]}")
        if watched and isinstance(res[1], list):
            for lg in res[1]:
                await self.sink.on_activity(self._activity_from_log(lg))
        await self._handle_mint_logs(res[0], {}, {})

    async def _block_meta(self, n: int) -> tuple[Optional[str], Optional[int]]:
        if n in self.head_info:
            return self.head_info[n]
        try:
            blk = await self.rpc.request("eth_getBlockByNumber", [hex(n), False])
        except RpcError:
            return None, None
        if not isinstance(blk, dict):
            return None, None
        self._record_head({"number": blk.get("number"), "hash": blk.get("hash"), "timestamp": blk.get("timestamp")}) \
            if n >= (self.status.last_block or 0) - 500 else None
        return blk.get("hash"), hex_to_int(blk.get("timestamp"))

    async def _handle_mint_logs(self, logs: list[dict], txs: dict, blocks: dict) -> None:
        first_log: dict[str, dict] = {}
        for lg in logs:
            addr = lg["address"].lower()
            if addr in self.known or addr in first_log or addr in self._inflight:
                continue
            first_log[addr] = lg
        if not first_log:
            return
        self._inflight.update(first_log)
        try:
            candidates: dict[str, dict] = {}
            await self._resolve_new_contracts(first_log, txs, candidates)
            if not candidates:
                return
            for n in {c["block"] for c in candidates.values()}:
                if n not in blocks:
                    h, ts = await self._block_meta(n)
                    blocks[n] = {"hash": h, "timestamp": hex(ts) if ts else None}
            res = await asyncio.gather(*(self._emit(addr, c, blocks) for addr, c in candidates.items()),
                                       return_exceptions=True)
            for addr, r in zip(candidates, res):
                if isinstance(r, BaseException):
                    if isinstance(r, ConnectionLost):
                        raise r
                    self.log.warning("emit %s failed: %s (will retry)", addr, r)
                else:
                    self.known.add(addr)      # only now: a failure above leaves it for the sweeper to retry
        finally:
            self._inflight.difference_update(first_log)

    def _remember_hash(self, n: int, h: Optional[str]) -> None:
        if h:
            self.block_hashes[n] = h
            self.block_hashes.move_to_end(n)
            while len(self.block_hashes) > 512:
                self.block_hashes.popitem(last=False)

    async def _resolve_new_contracts(self, first_log: dict[str, dict], txs: dict, candidates: dict) -> None:
        reg = registry(self.cfg)

        def recipient(lg: dict) -> Optional[str]:
            t = lg.get("topics") or []
            return ("0x" + t[2][-40:]).lower() if len(t) > 2 and t[2] else None

        addrs = list(first_log)
        calls = [("eth_getCode", [a, hex(hex_to_int(first_log[a]["blockNumber"]) - 1)]) for a in addrs]
        res = await gather_calls(self.rpc, calls)
        new_addrs, unproven = [], []
        for a, code in zip(addrs, res):
            if isinstance(code, ConnectionLost):
                raise code
            via_lp = reg.get(recipient(first_log[a]) or "")
            if isinstance(code, Exception):
                if via_lp:                      # minted straight to a known launchpad: a new token
                    new_addrs.append(a)
                    continue
                if self.getcode_historical_ok:
                    self.getcode_historical_ok = False
                    await self.sink.on_error(self.cfg.key, f"eth_getCode at previous block failed ({code}); "
                                             "using the first-mint-equals-total-supply check instead")
                unproven.append(a)
                continue
            if code in ("0x", "0x0", None, "") or via_lp:
                new_addrs.append(a)
            else:
                self.known.add(a)               # existed before this block: an old token minting more
        if unproven:
            # no historical state on this endpoint: a token whose first mint equals its whole supply is new
            sup = await gather_calls(self.rpc, [("eth_call", [{"to": a, "data": SEL_TOTAL_SUPPLY}, "latest"]) for a in unproven])
            for a, r in zip(unproven, sup):
                if isinstance(r, ConnectionLost):
                    raise r
                minted = hex_to_int(first_log[a].get("data") or "0x0") if (first_log[a].get("data") or "0x") != "0x" else None
                if not isinstance(r, Exception) and minted and decode_uint(r) == minted:
                    new_addrs.append(a)
                elif not isinstance(r, Exception) and minted:
                    self.known.add(a)           # supply already larger than this mint: an existing token
        missing = sorted({first_log[a]["transactionHash"] for a in new_addrs if first_log[a]["transactionHash"] not in txs})
        if missing:
            got = await self._call_retry([("eth_getTransactionByHash", [h]) for h in missing], attempts=3)
            for h, tx in zip(missing, got):
                if isinstance(tx, dict):
                    txs[h] = tx
        for a in new_addrs:
            lg = first_log[a]
            tx = txs.get(lg["transactionHash"], {"hash": lg["transactionHash"], "from": None, "to": None})
            direct = not tx.get("to") and tx.get("from") is not None
            to = (tx.get("to") or "").lower() or None
            rcpt = recipient(lg)
            if rcpt in reg:
                factory = rcpt
            elif to in reg:
                factory = to
            else:
                factory = None if direct else to
            candidates[a] = {"tx": tx, "block": hex_to_int(lg["blockNumber"]),
                             "source": "direct" if direct and not factory else "factory", "factory": factory}

    async def _trace_creates(self, nums: list[int], txs: dict, candidates: dict) -> None:
        res = await gather_calls(self.rpc, [("debug_traceBlockByNumber", [hex(n), {"tracer": "callTracer"}]) for n in nums])
        for n, r in zip(nums, res):
            if isinstance(r, RpcError):
                self.trace_enabled = False
                await self.sink.on_error(self.cfg.key, f"debug_traceBlockByNumber not available, tracing disabled: {r}")
                return
            if not isinstance(r, list):
                continue
            for item in r:
                txh = item.get("txHash")
                root = item.get("result") or {}

                def walk(frame: dict, depth: int) -> None:
                    if frame.get("error"):
                        return
                    if depth > 0 and frame.get("type") in ("CREATE", "CREATE2") and frame.get("to"):
                        addr = frame["to"].lower()
                        if addr not in candidates:
                            tx = txs.get(txh, {"hash": txh, "from": root.get("from"), "to": root.get("to")})
                            candidates[addr] = {"tx": tx, "block": n, "source": "trace",
                                                "factory": (frame.get("from") or "").lower() or None}
                        self.known.add(addr)
                    for c in frame.get("calls") or []:
                        walk(c, depth + 1)

                walk(root, 0)

    async def probe_metadata(self, addr: str) -> dict:
        sels = [SEL_NAME, SEL_SYMBOL, SEL_DECIMALS, SEL_TOTAL_SUPPLY]
        res = await gather_calls(self.rpc, [("eth_call", [{"to": addr, "data": s}, "latest"]) for s in sels])
        res = [None if isinstance(r, Exception) else r for r in res]
        name, symbol = decode_abi_string(res[0]), decode_abi_string(res[1])
        decimals, supply = decode_uint(res[2]), decode_uint(res[3])
        if decimals is not None and decimals > 255:
            decimals = None
        is_token = decimals is not None and supply is not None
        is_lp = bool(symbol and (symbol.upper() in LP_SYMBOLS or symbol.upper().endswith("-LP")))
        return {"name": name, "symbol": symbol, "decimals": decimals,
                "total_supply": format_supply(supply, decimals) if is_token else None,
                "is_token": is_token and not is_lp, "is_lp": is_lp}

    async def _emit(self, addr: str, c: dict, blocks: dict[int, dict]) -> None:
        tx, n = c["tx"], c["block"]
        blk = blocks.get(n, {})
        ts = hex_to_int(blk.get("timestamp"))
        try:
            meta = await self.probe_metadata(addr)
        except ConnectionLost:
            raise
        except Exception:  # noqa: BLE001
            meta = {"name": None, "symbol": None, "decimals": None, "total_supply": None, "is_token": False, "is_lp": False}
        self.pending_preds.pop(addr, None)
        dep = Deployment(
            chain=self.cfg.key, address=addr, tx_hash=tx.get("hash"), deployer=(tx.get("from") or "").lower() or None,
            stage=Stage.INCLUDED, block_number=n, block_hash=blk.get("hash"), timestamp=ts,
            name=meta["name"], symbol=meta["symbol"], decimals=meta["decimals"], total_supply=meta["total_supply"],
            is_token=meta["is_token"], source="lp" if meta.get("is_lp") else c["source"], factory=c["factory"],
        )
        if ts:
            self.status.record_latency(time.time() - ts)
        self.status.detected += 1
        self.awaiting[addr] = dep
        await self.sink.on_deployment(dep)
        if not dep.has_metadata and not meta.get("is_lp"):
            asyncio.create_task(self._retry_metadata(dep))

    async def _retry_metadata(self, dep: Deployment) -> None:
        for delay in (2, 10, 30, 120, 300, 900):   # some launchpads set name/ticker a little later
            await asyncio.sleep(delay)
            if self.rpc is None:
                continue
            try:
                meta = await self.probe_metadata(dep.address)
            except Exception:  # noqa: BLE001
                continue
            if meta["name"] or meta["symbol"]:
                upd = Deployment(chain=dep.chain, address=dep.address, tx_hash=dep.tx_hash, deployer=dep.deployer,
                                 stage=dep.stage, name=meta["name"], symbol=meta["symbol"], decimals=meta["decimals"],
                                 total_supply=meta["total_supply"], is_token=meta["is_token"])
                await self.sink.on_deployment(upd)
                return

    def _activity_from_log(self, lg: dict) -> ActivityEvent:
        topics = lg.get("topics") or []
        kind, detail = "event", ""
        if topics and topics[0] == TRANSFER_TOPIC and len(topics) >= 3:
            frm, to = topics[1][-40:], topics[2][-40:]
            if int(frm, 16) == 0:
                kind = "mint"
            elif int(to, 16) == 0:
                kind = "burn"
            else:
                kind = "transfer"
            detail = f"0x{frm[:6]}… → 0x{to[:6]}…"
        return ActivityEvent(chain=self.cfg.key, address=lg["address"].lower(), tx_hash=lg.get("transactionHash"),
                             kind=kind, block_number=hex_to_int(lg.get("blockNumber")), detail=detail)

    # ---------------------------------------------------------------- pending
    async def _pending_worker(self, q: asyncio.Queue) -> None:
        hashes_only = 0
        while True:
            tx = await q.get()
            if not isinstance(tx, dict):
                hashes_only += 1
                if hashes_only == 50:
                    self.status.pending_supported = False
                    await self.sink.on_error(self.cfg.key, "endpoint only sends pending tx hashes; PENDING stage unavailable")
                continue
            if tx.get("to") or not tx.get("input") or tx.get("input") == "0x":
                continue
            h = tx.get("hash")
            if not h or h in self.seen_pending:
                continue
            self.seen_pending.add(h)
            try:
                addr = create_address(tx["from"], hex_to_int(tx["nonce"]))
            except Exception:  # noqa: BLE001
                continue
            self.pending_preds[addr] = (time.time(), h)
            code = tx["input"].lower()
            looks_token = all(sel in code for sel in ("95d89b41", "313ce567", "a9059cbb"))  # symbol, decimals, transfer
            dep = Deployment(chain=self.cfg.key, address=addr, tx_hash=h, deployer=tx["from"].lower(),
                             stage=Stage.PENDING, source="direct", is_token=looks_token,
                             confirm_note="predicted address, contract does not exist yet")
            await self.sink.on_deployment(dep)

    # ----------------------------------------------------------- confirmations
    async def check_confirmations(self, head: int) -> None:
        now = time.time()
        # expire pending predictions that never made it into a block
        expiry = max(180.0, self.cfg.block_time * 30)
        for addr, (seen, h) in list(self.pending_preds.items()):
            if now - seen > expiry:
                self.pending_preds.pop(addr, None)
                await self.sink.on_deployment(Deployment(
                    chain=self.cfg.key, address=addr, tx_hash=h, deployer=None, stage=Stage.DROPPED,
                    confirm_note=f"not mined within {expiry / 60:.0f} min (dropped or replaced)"))
        if not self.awaiting or self.rpc is None:
            return
        if self.confirm_mode == "depth":
            limit = head - self.confirm_value
            note = f"{self.confirm_value} blocks deep"
        else:
            try:
                tb = await self.rpc.request("eth_getBlockByNumber", [self.confirm_value, False])
            except RpcError as e:
                await self.sink.on_error(self.cfg.key, f"'{self.confirm_value}' block tag unsupported ({e}); using depth 12")
                self.confirm_mode, self.confirm_value = "depth", 12
                return
            limit = hex_to_int((tb or {}).get("number")) or -1
            note = f"{self.confirm_value} block"
        ready = [d for d in self.awaiting.values() if d.block_number is not None and d.block_number <= limit]
        if not ready:
            # stop tracking very old entries
            for a, d in list(self.awaiting.items()):
                if now - d.detected_at > 6 * 3600:
                    self.awaiting.pop(a, None)
            return
        nums = sorted({d.block_number for d in ready})
        res = await gather_calls(self.rpc, [("eth_getBlockByNumber", [hex(n), False]) for n in nums])
        canon = {n: (r or {}).get("hash") for n, r in zip(nums, res) if isinstance(r, dict)}
        for d in ready:
            ch = canon.get(d.block_number)
            if ch is None:
                continue
            self.awaiting.pop(d.address, None)
            if d.block_hash is None or ch == d.block_hash:
                await self.sink.on_deployment(Deployment(
                    chain=d.chain, address=d.address, tx_hash=d.tx_hash, deployer=d.deployer, stage=Stage.CONFIRMED,
                    block_number=d.block_number, block_hash=ch, confirm_note=note))
            else:
                await self._handle_reorg(d)

    async def _handle_reorg(self, d: Deployment) -> None:
        try:
            rc = await self.rpc.request("eth_getTransactionReceipt", [d.tx_hash])
        except Exception:  # noqa: BLE001
            rc = None
        if isinstance(rc, dict) and hex_to_int(rc.get("status")) == 1:
            d.block_number = hex_to_int(rc.get("blockNumber"))
            d.block_hash = rc.get("blockHash")
            self.awaiting[d.address] = d          # re-included in another block: keep waiting
        else:
            await self.sink.on_deployment(Deployment(
                chain=d.chain, address=d.address, tx_hash=d.tx_hash, deployer=d.deployer, stage=Stage.DROPPED,
                confirm_note="block was reorganised out"))
