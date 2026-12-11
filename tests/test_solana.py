import asyncio
import base64
import contextlib
import struct
import time

import pytest
from solders.keypair import Keypair

from dabot.config import ChainConfig, Config
from dabot.db import Database
from dabot.dispatcher import Dispatcher
from dabot.models import ChainState, Stage
from dabot.monitors.solana import (PUMP_CREATE_DISC, PUMP_MINT_AUTHORITY, TOKEN_PROGRAM, SolanaMonitor,
                                   decode_pump_create, extract_mints, parse_metaplex)
from tests.mockchain import FakeBot, MockHttp, MockPumpPortal, MockSolana
from tests.test_evm import wait_for


def bstr(s: str) -> bytes:
    b = s.encode()
    return struct.pack("<I", len(b)) + b


def pump_event(name, symbol, mint, user) -> str:
    bc = bytes(Keypair().pubkey())
    data = PUMP_CREATE_DISC + bstr(name) + bstr(symbol) + bstr("https://ipfs.io/x") + bytes(mint) + bc + bytes(user) \
        + bytes(user) + struct.pack("<q", int(time.time()))
    return "Program data: " + base64.b64encode(data).decode()


def test_decoders():
    mint, user = Keypair().pubkey(), Keypair().pubkey()
    ev = decode_pump_create(pump_event("Cat Coin", "CAT", mint, user)[len("Program data: "):])
    assert ev["name"] == "Cat Coin" and ev["symbol"] == "CAT" and ev["mint"] == str(mint) and ev["user"] == str(user)
    assert decode_pump_create(base64.b64encode(b"\x00" * 200).decode()) is None
    meta = bytes([4]) + b"\x01" * 64 + bstr("Dog\x00\x00\x00") + bstr("DOG\x00")
    assert parse_metaplex(meta) == {"name": "Dog", "symbol": "DOG"}
    tx = {"transaction": {"message": {"accountKeys": [{"pubkey": "Payer111"}], "instructions": []}},
          "meta": {"innerInstructions": [{"instructions": [
              {"program": "spl-token", "parsed": {"type": "initializeMint2", "info": {"mint": "MintAAA", "decimals": 6}}}]}]}}
    assert extract_mints(tx) == [{"mint": "MintAAA", "decimals": 6, "program": "spl-token", "authority": None}]


@contextlib.asynccontextmanager
async def harness(mode="launchpads", pumpportal=False, watch=()):
    sol = MockSolana()
    ws_url = await sol.start()
    http = MockHttp(sol.handle_http)
    http_url = await http.start()
    pp = MockPumpPortal() if pumpportal else None
    pp_url = await pp.start() if pp else ""
    c = ChainConfig(key="solana", type="solana", name="Solana", short="SOL", explorer="https://solscan.io",
                    wss=[ws_url], http=[http_url], block_time=0.4, confirm="commitment:confirmed", mode=mode,
                    pumpportal=pp_url, stall_timeout=30, workers=2)
    cfg = Config(bot_token="x", admin_ids=[42], alert_chat_ids=[], db_path=":memory:", chains={"solana": c})
    db = Database(":memory:")
    await db.open()
    for name, sym in watch:
        await db.add_watch(name, sym, "any", None, user_id=42)
    disp = Dispatcher(cfg, db)
    await disp.load()
    bot = FakeBot()
    disp.start(bot)
    mon = SolanaMonitor(c, disp, db)
    try:
        yield sol, pp, mon, disp, db, bot
    finally:
        await mon.stop()
        await disp.stop()
        await db.close()
        await sol.stop()
        await http.stop()
        if pp:
            await pp.stop()


async def dep_of(db, addr):
    for d in await db.recent_deployments(limit=100):
        if d.address == addr:
            return d
    return None


async def wait_dep(db, addr, stage=None, timeout=8.0):
    t0 = time.time()
    while time.time() - t0 < timeout:
        d = await dep_of(db, addr)
        if d and (stage is None or d.stage == stage):
            return d
        await asyncio.sleep(0.05)
    raise AssertionError(f"{addr} not stored at {stage}")


async def test_pump_launch_processed_then_confirmed():
    async with harness(watch=[("Frog King", "FROG")]) as (sol, pp, mon, disp, db, bot):
        mon.start()
        await wait_for(lambda: mon.status.state == ChainState.ONLINE and len(sol.subs) == 3)
        mint, user = Keypair().pubkey(), Keypair().pubkey()
        logs = ["Program 6EF8 invoke [1]", "Program log: Instruction: Create", "Program log: Instruction: InitializeMint2",
                pump_event("Frog King", "FROG", mint, user)]
        await sol.logs(PUMP_MINT_AUTHORITY, "processed", "sig1", logs)
        await wait_for(lambda: len(bot.sent) == 1)
        t = bot.sent[0]["text"]
        assert "NEW TOKEN DEPLOYMENT DETECTED" in t and "Frog King" in t and "$FROG" in t and str(mint) in t and str(user) in t
        assert "Solana" in t and "In a block" in t
        await sol.logs(PUMP_MINT_AUTHORITY, "confirmed", "sig1", logs)
        await wait_dep(db, str(mint), Stage.CONFIRMED)
        assert len(bot.sent) == 1
        # a failed tx is ignored
        await sol.logs(PUMP_MINT_AUTHORITY, "processed", "sig2", logs, err={"x": 1})
        await asyncio.sleep(0.3)
        assert len(bot.sent) == 1


async def test_unrecognised_event_falls_back_to_get_transaction():
    async with harness() as (sol, pp, mon, disp, db, bot):
        mon.start()
        await wait_for(lambda: len(sol.subs) == 3)
        sol.txs["sig9"] = {"slot": 1002, "blockTime": int(time.time()),
                           "transaction": {"message": {"accountKeys": [{"pubkey": "Payer9"}], "instructions": [
                               {"program": "spl-token-2022", "parsed": {"type": "initializeMint", "info": {"mint": "Mint9", "decimals": 6}}}]}},
                           "meta": {"innerInstructions": []}}
        logs = ["Program log: Instruction: InitializeMint"]
        await sol.logs(PUMP_MINT_AUTHORITY, "processed", "sig9", logs)
        await sol.logs(PUMP_MINT_AUTHORITY, "confirmed", "sig9", logs)
        await wait_dep(db, "Mint9", Stage.CONFIRMED)
        assert bot.sent == []


async def test_all_mints_mode_uses_token_program_and_skips_nfts():
    async with harness(mode="all_mints") as (sol, pp, mon, disp, db, bot):
        mon.start()
        await wait_for(lambda: len(sol.subs) == 2 and all(m != PUMP_MINT_AUTHORITY for _, m, _ in sol.subs.values()))
        for sig, mint, dec in (("s1", "MintNFT", 0), ("s2", "MintFT", 9)):
            sol.txs[sig] = {"slot": 5, "blockTime": int(time.time()),
                            "transaction": {"message": {"accountKeys": [{"pubkey": "PayerX"}], "instructions": [
                                {"program": "spl-token", "parsed": {"type": "initializeMint2", "info": {"mint": mint, "decimals": dec}}}]}},
                            "meta": {}}
            await sol.logs(TOKEN_PROGRAM, "processed", sig, ["Program log: Instruction: InitializeMint2"])
        await wait_dep(db, "MintFT")
        await asyncio.sleep(0.3)
        assert await dep_of(db, "MintNFT") is None


async def test_pumpportal_feed_and_dedupe_with_onchain():
    async with harness(pumpportal=True, watch=[("Portal Pup", "PUP")]) as (sol, pp, mon, disp, db, bot):
        mon.start()
        await asyncio.wait_for(pp.subscribed.wait(), 5)
        await wait_for(lambda: len(sol.subs) == 3)
        mint, user = Keypair().pubkey(), Keypair().pubkey()
        await pp.emit({"signature": "sigPP", "mint": str(mint), "traderPublicKey": str(user), "txType": "create",
                       "name": "Portal Pup", "symbol": "PUP"})
        await wait_for(lambda: len(bot.sent) == 1)
        assert "Portal Pup" in bot.sent[0]["text"]
        logs = ["Program log: Instruction: InitializeMint2", pump_event("Portal Pup", "PUP", mint, user)]
        await sol.logs(PUMP_MINT_AUTHORITY, "processed", "sigPP", logs)
        await sol.logs(PUMP_MINT_AUTHORITY, "confirmed", "sigPP", logs)
        await wait_dep(db, str(mint), Stage.CONFIRMED)
        await asyncio.sleep(0.2)
        assert len(bot.sent) == 1, "same token from two sources must not alert twice"
        assert mon.pumpportal_state == "connected"
