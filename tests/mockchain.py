"""A tiny in-process EVM node + Solana node simulator for tests (WS JSON-RPC)."""
from __future__ import annotations

import asyncio
import json
import time

import websockets
from aiohttp import web

from dabot.evmutil import SEL_DECIMALS, SEL_NAME, SEL_SYMBOL, SEL_TOTAL_SUPPLY, TRANSFER_TOPIC, ZERO_TOPIC


def abi_string(s: str) -> str:
    b = s.encode()
    pad = b + b"\0" * ((32 - len(b) % 32) % 32)
    return "0x" + (32).to_bytes(32, "big").hex() + len(b).to_bytes(32, "big").hex() + pad.hex()


def abi_uint(n: int) -> str:
    return "0x" + n.to_bytes(32, "big").hex()


class MockEvm:
    def __init__(self, chain_id: int = 56):
        self.chain_id = chain_id
        self.blocks: list[dict] = []
        self.receipts: dict[str, dict] = {}
        self.logs: list[dict] = []
        self.code: dict[str, int] = {}        # address -> block number where code appeared
        self.tokens: dict[str, tuple] = {}    # address -> (name, symbol, decimals, supply)
        self.subs: dict[str, tuple] = {}
        self.conns: set = set()
        self.server = None
        self.port = None
        self.sub_counter = 0
        self.support_pending = True
        self.calls: list[str] = []
        self.historical_state = True          # False: eth_getCode at an older block fails (pruned node)
        self.mute_logs = False                # True: log notifications are lost (flaky public WebSocket)
        self._mk_block([])

    # ---- chain building
    def _mk_block(self, txs: list[dict]) -> dict:
        n = len(self.blocks)
        h = "0x" + f"{n:064x}"
        blk = {"number": hex(n), "hash": h, "timestamp": hex(int(time.time())), "transactions": txs}
        for tx in txs:
            tx["blockNumber"] = hex(n)
        self.blocks.append(blk)
        return blk

    async def mine(self, txs=None, logs=None) -> dict:
        txs = txs or []
        blk = self._mk_block(txs)
        n = len(self.blocks) - 1
        for lg in logs or []:
            lg["blockNumber"] = hex(n)
            self.logs.append(lg)
        for tx in txs:
            self.receipts[tx["hash"]] = {"status": "0x1", "contractAddress": tx.get("_creates"),
                                         "blockNumber": hex(n), "blockHash": blk["hash"]}
            if tx.get("_creates"):
                self.code[tx["_creates"]] = n
        await self._notify("newHeads", {"number": blk["number"], "hash": blk["hash"], "timestamp": blk["timestamp"]})
        for lg in logs or [] if not self.mute_logs else []:
            await self._notify("logs", lg)
        return blk

    async def broadcast_pending(self, tx: dict) -> None:
        await self._notify("newPendingTransactions", tx)

    @staticmethod
    def _log_match(f: dict, lg: dict) -> bool:
        if "address" in f and lg["address"].lower() not in [x.lower() for x in f["address"]]:
            return False
        for i, t in enumerate(f.get("topics") or []):
            if t is not None and (len(lg["topics"]) <= i or lg["topics"][i] != t):
                return False
        return True

    async def _notify(self, kind: str, result) -> None:
        for sid, (ws, k) in list(self.subs.items()):
            if isinstance(k, tuple):
                if kind != "logs" or k[0] != "logs" or not self._log_match(k[1], result):
                    continue
                try:
                    await ws.send(json.dumps({"jsonrpc": "2.0", "method": "eth_subscription",
                                              "params": {"subscription": sid, "result": result}}))
                except Exception:
                    pass
                continue
            if k == kind:
                try:
                    await ws.send(json.dumps({"jsonrpc": "2.0", "method": "eth_subscription",
                                              "params": {"subscription": sid, "result": result}}))
                except Exception:
                    pass

    # ---- rpc
    def _blk(self, p):
        if p in ("latest", "safe", "finalized"):
            n = len(self.blocks) - 1
            if p == "finalized":
                n = max(0, n - 2)
            return n
        return int(p, 16)

    def handle(self, method: str, params: list, ws=None):
        self.calls.append(method)
        if method == "eth_chainId":
            return hex(self.chain_id)
        if method == "eth_blockNumber":
            return hex(len(self.blocks) - 1)
        if method == "eth_getBlockByNumber":
            n = self._blk(params[0])
            if n >= len(self.blocks):
                return None
            b = dict(self.blocks[n])
            if not params[1]:
                b["transactions"] = [t["hash"] for t in b["transactions"]]
            return b
        if method == "eth_getTransactionReceipt":
            return self.receipts.get(params[0])
        if method == "eth_getLogs":
            f = params[0]
            a, b = int(f["fromBlock"], 16), int(f["toBlock"], 16)
            return [lg for lg in self.logs if a <= int(lg["blockNumber"], 16) <= b and self._log_match(f, lg)]
        if method == "eth_getTransactionByHash":
            for blk in self.blocks:
                for tx in blk["transactions"]:
                    if tx["hash"] == params[0]:
                        return tx
            return None
        if method == "eth_unsubscribe":
            return self.subs.pop(params[0], None) is not None
        if method == "eth_getCode":
            addr, blk = params[0].lower(), self._blk(params[1])
            if not self.historical_state and params[1] != "latest":
                raise ValueError("missing trie node (state not available)")
            created = self.code.get(addr)
            return "0x6080" if created is not None and created <= blk else "0x"
        if method == "eth_call":
            to, data = params[0]["to"].lower(), params[0]["data"]
            t = self.tokens.get(to)
            if not t:
                return "0x"
            return {SEL_NAME: abi_string(t[0]), SEL_SYMBOL: abi_string(t[1]),
                    SEL_DECIMALS: abi_uint(t[2]), SEL_TOTAL_SUPPLY: abi_uint(t[3])}[data]
        if method == "eth_subscribe":
            if params[0] == "newPendingTransactions" and not self.support_pending:
                raise ValueError("unsupported")
            self.sub_counter += 1
            sid = hex(self.sub_counter)
            self.subs[sid] = (ws, ("logs", params[1]) if params[0] == "logs" else params[0])
            return sid
        raise ValueError(f"method {method} not found")

    async def _ws_handler(self, ws):
        self.conns.add(ws)
        try:
            async for raw in ws:
                m = json.loads(raw)
                try:
                    res = self.handle(m["method"], m.get("params", []), ws)
                    out = {"jsonrpc": "2.0", "id": m["id"], "result": res}
                except Exception as e:
                    out = {"jsonrpc": "2.0", "id": m["id"], "error": {"code": -32601, "message": str(e)}}
                await ws.send(json.dumps(out))
        except Exception:
            pass
        finally:
            self.conns.discard(ws)
            for sid in [s for s, (w, _) in self.subs.items() if w is ws]:
                self.subs.pop(sid, None)

    async def start(self, port: int = 0):
        self.server = await websockets.serve(self._ws_handler, "127.0.0.1", port)
        self.port = self.server.sockets[0].getsockname()[1]
        return f"ws://127.0.0.1:{self.port}"

    async def drop_connections(self):
        for ws in list(self.conns):
            await ws.close()

    async def stop(self):
        self.server.close()
        await self.server.wait_closed()


class MockHttp:
    """HTTP JSON-RPC front for a handler function (supports batches)."""
    def __init__(self, handler):
        self.handler = handler
        self.runner = None

    async def start(self) -> str:
        async def h(req):
            body = await req.json()
            def one(m):
                try:
                    return {"jsonrpc": "2.0", "id": m["id"], "result": self.handler(m["method"], m.get("params", []))}
                except Exception as e:
                    return {"jsonrpc": "2.0", "id": m["id"], "error": {"code": -32601, "message": str(e)}}
            return web.json_response([one(m) for m in body] if isinstance(body, list) else one(body))
        app = web.Application()
        app.router.add_post("/", h)
        self.runner = web.AppRunner(app)
        await self.runner.setup()
        site = web.TCPSite(self.runner, "127.0.0.1", 0)
        await site.start()
        port = site._server.sockets[0].getsockname()[1]
        return f"http://127.0.0.1:{port}/"

    async def stop(self):
        await self.runner.cleanup()


class FakeMessage:
    _n = 0

    def __init__(self):
        FakeMessage._n += 1
        self.message_id = FakeMessage._n


class FakeBot:
    def __init__(self):
        self.sent: list[dict] = []
        self.edits: list[dict] = []

    async def send_message(self, chat_id, text, **kw):
        m = FakeMessage()
        self.sent.append({"chat_id": chat_id, "text": text, "id": m.message_id, **kw})
        return m

    async def edit_message_text(self, text, chat_id=None, message_id=None, **kw):
        self.edits.append({"chat_id": chat_id, "message_id": message_id, "text": text})
        return True


class MockSolana:
    """Solana PubSub (logsSubscribe) + HTTP RPC (getSlot/getTransaction/getAccountInfo)."""
    def __init__(self):
        self.subs: dict[int, tuple] = {}
        self.n = 0
        self.txs: dict[str, dict] = {}
        self.accounts: dict[str, dict] = {}
        self.sig_log: list[tuple[str, str]] = []     # (address, signature), oldest first
        self.conns: set = set()
        self.server = None

    def handle_http(self, method, params):
        if method == "getSlot":
            return 1000
        if method == "getTransaction":
            return self.txs.get(params[0])
        if method == "getAccountInfo":
            return {"value": self.accounts.get(params[0])}
        if method == "getSignaturesForAddress":
            addr, opts = params[0], (params[1] if len(params) > 1 else {})
            sigs = [sg for a, sg in reversed(self.sig_log) if a == addr]
            if opts.get("before") in sigs:
                sigs = sigs[sigs.index(opts["before"]) + 1:]
            if opts.get("until") in sigs:
                sigs = sigs[:sigs.index(opts["until"])]
            return [{"signature": sg, "err": None, "slot": 1000} for sg in sigs[:opts.get("limit", 1000)]]
        raise ValueError(method)

    async def _ws(self, ws):
        self.conns.add(ws)
        try:
            async for raw in ws:
                m = json.loads(raw)
                if m["method"] == "logsSubscribe":
                    self.n += 1
                    self.subs[self.n] = (ws, m["params"][0]["mentions"][0], m["params"][1]["commitment"])
                    await ws.send(json.dumps({"jsonrpc": "2.0", "id": m["id"], "result": self.n}))
                else:
                    await ws.send(json.dumps({"jsonrpc": "2.0", "id": m["id"], "result": True}))
        except Exception:
            pass
        finally:
            self.conns.discard(ws)

    async def logs(self, mention, commitment, signature, logs, slot=1001, err=None):
        for sid, (ws, men, com) in list(self.subs.items()):
            if men == mention and com == commitment:
                await ws.send(json.dumps({"jsonrpc": "2.0", "method": "logsNotification", "params": {
                    "subscription": sid,
                    "result": {"context": {"slot": slot}, "value": {"signature": signature, "err": err, "logs": logs}}}}))

    async def start(self):
        self.server = await websockets.serve(self._ws, "127.0.0.1", 0)
        return f"ws://127.0.0.1:{self.server.sockets[0].getsockname()[1]}"

    async def stop(self):
        self.server.close()
        await self.server.wait_closed()


class MockPumpPortal:
    def __init__(self):
        self.conns = set()
        self.server = None
        self.subscribed = asyncio.Event()

    async def _ws(self, ws):
        self.conns.add(ws)
        try:
            async for raw in ws:
                if json.loads(raw).get("method") == "subscribeNewToken":
                    self.subscribed.set()
        except Exception:
            pass
        finally:
            self.conns.discard(ws)

    async def emit(self, msg: dict):
        for ws in list(self.conns):
            await ws.send(json.dumps(msg))

    async def start(self):
        self.server = await websockets.serve(self._ws, "127.0.0.1", 0)
        return f"ws://127.0.0.1:{self.server.sockets[0].getsockname()[1]}"

    async def stop(self):
        self.server.close()
        await self.server.wait_closed()
