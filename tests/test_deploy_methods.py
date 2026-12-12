"""Traditional AND launchpad token creation on every chain, with the shared team watchlist.

Covers the 11 cases requested:
 1-6  traditional + launchpad deployments on BSC (Flap), Core Chain and Ethereum (EVM monitor, real WS flow)
 7-8  traditional SPL token + launchpad tokens on Solana (Metaplex path, pump.fun, LaunchLab)
 9-10 name-only and ticker-only matches
 11   every alert reaches all three team members
"""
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
from dabot.evmutil import TRANSFER_TOPIC, ZERO_TOPIC, create_address
from dabot.launchpads import deployment_method
from dabot.models import ChainState, Stage
from dabot.monitors.evm import EvmMonitor
from dabot.monitors.solana import METAPLEX, PUMP_MINT_AUTHORITY, SolanaMonitor, metaplex_pda
from tests.mockchain import FakeBot, MockEvm, MockHttp, MockSolana
from tests.test_solana import pump_event

TEAM = [42, 501, 502]
DEPLOYER = "0x" + "ab" * 20
FLAP_PORTAL = "0xe2ce6ab80874fa9fa2aae65d277dd6b8e65c9de0"
CORE_PAD = "0x" + "c0" * 20
ETH_PAD = "0x" + "e7" * 20
UNLISTED = "0x" + "99" * 20
ERC20_INIT = "0x6080" + "95d89b41" + "313ce567" + "a9059cbb"
CHAINS = {"bsc": (56, "BNB Smart Chain", {}), "core": (1116, "Core Chain", {"CorePad": [CORE_PAD]}),
          "ethereum": (1, "Ethereum", {"EthPad": [ETH_PAD]}), "base": (8453, "Base", {}),
          "robinhood": (4663, "Robinhood Chain", {})}
CLANKER = "0xe85a59c628f7d27878aceb4bf3b35733630083a9"
BANKR_AIRLOCK = "0x660eaaedebc968f8f3694354fa8ec0b4c5ba8d12"
LAUNCHPAD_OF = {"bsc": (FLAP_PORTAL, "Flap"), "core": (CORE_PAD, "CorePad"), "ethereum": (ETH_PAD, "EthPad"),
                "base": (CLANKER, "Clanker"), "robinhood": ("0x26605f322f7ff986f381bb9a6e3f5dab0beaeb09", "Flap")}


async def wait_for(cond, timeout=8.0):
    t0 = time.time()
    while time.time() - t0 < timeout:
        if cond():
            return
        await asyncio.sleep(0.05)
    raise AssertionError("condition not met in time")


async def team_dispatcher(cfg, watch):
    db = Database(":memory:")
    await db.open()
    for name, sym, chain in watch:
        await db.add_watch(name, sym, chain, None, user_id=42)
    disp = Dispatcher(cfg, db)
    await disp.load()
    disp.share_ids = [501, 502]          # two friends added with /share who opened the bot
    bot = FakeBot()
    disp.start(bot)
    return db, disp, bot


@contextlib.asynccontextmanager
async def evm_env(key, watch):
    chain_id, name, pads = CHAINS[key]
    chain = MockEvm(chain_id=chain_id)
    url = await chain.start()
    ccfg = ChainConfig(key=key, type="evm", name=name, short=key.upper(), explorer="https://x.io", chain_id=chain_id,
                       wss=[url], block_time=0.2, confirm="depth:2", pending=False, stall_timeout=30, mode="lean",
                       launchpads=pads)
    cfg = Config(bot_token="x", admin_ids=[42], alert_chat_ids=[], db_path=":memory:", chains={key: ccfg})
    db, disp, bot = await team_dispatcher(cfg, watch)
    mon = EvmMonitor(ccfg, disp, db)
    try:
        mon.start()
        await wait_for(lambda: mon.status.state == ChainState.ONLINE)
        await wait_for(lambda: len(chain.subs) >= 1)
        await asyncio.sleep(0.2)
        yield chain, mon, disp, db, bot, ccfg
    finally:
        await mon.stop()
        await disp.stop()
        await db.close()
        await chain.stop()


def mint_log(token, to, h, amount=10 ** 27):
    return {"address": token, "topics": [TRANSFER_TOPIC, ZERO_TOPIC, "0x" + "0" * 24 + to[2:]],
            "data": hex(amount), "transactionHash": h}


def traditional(chain, nonce, h, meta):
    addr = create_address(DEPLOYER, nonce)
    chain.tokens[addr] = meta
    tx = {"hash": h, "from": DEPLOYER, "to": None, "nonce": hex(nonce), "input": ERC20_INIT, "_creates": addr}
    return tx, addr, [mint_log(addr, DEPLOYER, h, meta[3])]


def via_launchpad(chain, pad, token, h, meta, predeployed=False):
    chain.tokens[token] = meta
    chain.code[token] = 0 if predeployed else len(chain.blocks)
    tx = {"hash": h, "from": DEPLOYER, "to": pad, "nonce": "0x1", "input": "0x519ebb10"}
    return tx, token, [mint_log(token, pad, h, meta[3])]


async def team_got(bot, addr, n_before):
    await wait_for(lambda: sum(addr in s["text"] for s in bot.sent) >= 3)
    await asyncio.sleep(0.2)
    got = [s for s in bot.sent if addr in s["text"]]
    assert sorted(s["chat_id"] for s in got) == TEAM, "every team member gets exactly one alert"
    return got[0]["text"]


@pytest.mark.parametrize("key", ["bsc", "core", "ethereum", "robinhood", "base"])
async def test_evm_traditional_and_launchpad(key):
    watch = [("Baby Peppin", "PEPPIN", key), ("Moon Dog", "MDOG", key)]
    async with evm_env(key, watch) as (chain, mon, disp, db, bot, ccfg):
        # traditional deployment, NAME-only match
        tx, addr, logs = traditional(chain, 3, "0x" + "31" * 32, ("Baby Peppin", "ABC", 18, 10 ** 27))
        await chain.mine([tx], logs)
        t = await team_got(bot, addr, 0)
        assert "Deployment Method:</b> 📜 Traditional" in t and "Name match" in t and "Ticker match" not in t

        # launchpad deployment, TICKER-only match
        pad, pad_name = LAUNCHPAD_OF[key]
        token = "0x" + "77" * 18 + "8888"
        tx, addr, logs = via_launchpad(chain, pad, token, "0x" + "32" * 32, ("Different Name", "MDOG", 18, 10 ** 27))
        await chain.mine([tx], logs)
        t = await team_got(bot, addr, 3)
        assert "Deployment Method:</b> 🏭 Launchpad" in t and f"Launchpad Name:</b> {pad_name}" in t
        assert "Ticker match" in t and DEPLOYER in t

        # unrelated launchpad token: no alert
        tx, addr, logs = via_launchpad(chain, pad, "0x" + "66" * 20, "0x" + "33" * 32, ("Nope", "NOPE", 18, 1))
        await chain.mine([tx], logs)
        await wait_for(lambda: mon.status.detected >= 3)
        await asyncio.sleep(0.3)
        assert len(bot.sent) == 6


async def test_flap_token_with_predeployed_vanity_address_and_pruned_node():
    """Launchpads that pre-create vanity contracts, and endpoints without historical state."""
    watch = [("Flap Cat", "FCAT", "bsc"), ("Plain Coin", "PLAIN", "bsc"), ("Odd Pad", "ODD", "bsc")]
    async with evm_env("bsc", watch) as (chain, mon, disp, db, bot, ccfg):
        token = "0x" + "12" * 18 + "7777"
        tx, addr, logs = via_launchpad(chain, FLAP_PORTAL, token, "0x" + "41" * 32, ("Flap Cat", "FCAT", 18, 10 ** 27),
                                       predeployed=True)
        await chain.mine([tx], logs)
        t = await team_got(bot, addr, 0)
        assert "Launchpad Name:</b> Flap" in t
        # node without historical state: a first mint equal to the whole supply proves a new token
        chain.historical_state = False
        tx, addr, logs = traditional(chain, 8, "0x" + "42" * 32, ("Plain Coin", "PLAIN", 18, 5 * 10 ** 26))
        await chain.mine([tx], logs)
        await team_got(bot, addr, 3)
        # unlisted factory: still detected, labelled with its address
        tx, addr, logs = via_launchpad(chain, UNLISTED, "0x" + "13" * 20, "0x" + "43" * 32, ("Odd Pad Token", "ODD", 18, 10 ** 24))
        await chain.mine([tx], logs)
        t = await team_got(bot, addr, 6)
        assert "Unlisted factory contract " + UNLISTED in t


# ------------------------------------------------------------------- Solana
def metaplex_account(name, symbol):
    def s(x):
        b = x.encode()
        return struct.pack("<I", len(b)) + b
    data = bytes([4]) + bytes(32) + bytes(32) + s(name) + s(symbol) + s("https://x")
    return {"data": [base64.b64encode(data).decode(), "base64"]}


def spl_tx(mint, payer, extra_keys=()):
    pda = metaplex_pda(mint)
    return {"slot": 2000, "blockTime": int(time.time()),
            "transaction": {"message": {
                "accountKeys": [{"pubkey": payer}] + [{"pubkey": k} for k in extra_keys],
                "instructions": [
                    {"program": "spl-token", "parsed": {"type": "initializeMint2", "info": {"mint": mint, "decimals": 9}}},
                    {"programId": METAPLEX, "accounts": [pda, mint, payer, payer, payer], "data": "x"}]}},
            "meta": {"innerInstructions": []}}


@contextlib.asynccontextmanager
async def sol_env(watch):
    sol = MockSolana()
    ws_url = await sol.start()
    http = MockHttp(sol.handle_http)
    http_url = await http.start()
    c = ChainConfig(key="solana", type="solana", name="Solana", short="SOL", explorer="https://solscan.io",
                    wss=[ws_url], http=[http_url], block_time=0.4, confirm="commitment:confirmed", mode="launchpads",
                    stall_timeout=30, workers=2)
    cfg = Config(bot_token="x", admin_ids=[42], alert_chat_ids=[], db_path=":memory:", chains={"solana": c})
    db, disp, bot = await team_dispatcher(cfg, watch)
    mon = SolanaMonitor(c, disp, db)
    try:
        mon.start()
        await wait_for(lambda: mon.status.state == ChainState.ONLINE and len(sol.subs) == 3)
        yield sol, mon, disp, db, bot
    finally:
        await mon.stop()
        await disp.stop()
        await db.close()
        await sol.stop()
        await http.stop()


async def test_solana_traditional_and_launchpads():
    watch = [("Sol Traditional", "STRAD", "solana"), ("Pump Frog", "PFROG", "solana"), ("Bonk Bird", "BBIRD", "solana"),
             ("Nft Thing", "NFT", "solana")]
    async with sol_env(watch) as (sol, mon, disp, db, bot):
        payer = str(Keypair().pubkey())
        create_logs = ["Program metaqbxxUerdq28cj1RbAWkYQm3ybzjb6a8bt518x1s invoke [1]",
                       "Program log: IX: Create Metadata Accounts v3", "Program metaqbx success"]
        # 7) traditional SPL token (mint + Metaplex metadata), NAME-only match
        mint = str(Keypair().pubkey())
        sol.txs["sigT"] = spl_tx(mint, payer)
        sol.accounts[metaplex_pda(mint)] = metaplex_account("Sol Traditional", "XYZ")
        await sol.logs(METAPLEX, "confirmed", "sigT", create_logs)
        t = await team_got(bot, mint, 0)
        assert "Deployment Method:</b> 📜 Traditional" in t and "Name match" in t and payer in t

        # 8a) pump.fun launchpad (fast path), TICKER-only match
        pmint, user = Keypair().pubkey(), Keypair().pubkey()
        logs = ["Program log: Instruction: Create", pump_event("Other Name", "PFROG", pmint, user)]
        await sol.logs(PUMP_MINT_AUTHORITY, "processed", "sigP", logs)
        t = await team_got(bot, str(pmint), 3)
        assert "Launchpad Name:</b> pump.fun" in t and "Ticker match" in t
        # the pump.fun tx also creates Metaplex metadata: it must not be looked up / alerted twice
        await sol.logs(METAPLEX, "confirmed", "sigP", logs + ["Program 6EF8rrecthR5Dkzon8Nwu78hRvfCKubJ14M5uBEwF6P invoke [1]",
                                                              "Program log: IX: Create Metadata Accounts v3"])

        # 8b) Raydium LaunchLab (letsbonk) launchpad through the Metaplex path
        bmint = str(Keypair().pubkey())
        sol.txs["sigB"] = spl_tx(bmint, payer, extra_keys=["LanMV9sAd7wArD4vJFi2qDdfnVhFxYSUg6eADduJ3uj"])
        sol.accounts[metaplex_pda(bmint)] = metaplex_account("Bonk Bird", "BBIRD")
        await sol.logs(METAPLEX, "confirmed", "sigB", create_logs)
        t = await team_got(bot, bmint, 6)
        assert "Launchpad Name:</b> Raydium LaunchLab" in t and "Name match + Ticker match" in t

        # NFTs (0 decimals) are skipped
        nmint = str(Keypair().pubkey())
        tx = spl_tx(nmint, payer)
        tx["transaction"]["message"]["instructions"][0]["parsed"]["info"]["decimals"] = 0
        sol.txs["sigN"] = tx
        sol.accounts[metaplex_pda(nmint)] = metaplex_account("Nft Thing", "NFT")
        await sol.logs(METAPLEX, "confirmed", "sigN", create_logs)
        await asyncio.sleep(0.6)
        assert len(bot.sent) == 9 and not any(nmint in s["text"] for s in bot.sent)


async def test_no_lookups_when_watchlist_is_empty():
    async with sol_env([]) as (sol, mon, disp, db, bot):
        mint = str(Keypair().pubkey())
        sol.txs["sigE"] = spl_tx(mint, str(Keypair().pubkey()))
        await sol.logs(METAPLEX, "confirmed", "sigE", ["Program log: IX: Create Metadata Accounts v3"])
        await asyncio.sleep(0.4)
        assert mon.spl_seen == 0 and bot.sent == []


def test_method_labels():
    from dabot.models import Deployment
    bsc = ChainConfig(key="bsc", type="evm", name="BSC", short="BSC", explorer="x")
    d = Deployment(chain="bsc", address="0x" + "1" * 36 + "4444", tx_hash="t", deployer=None, stage=Stage.INCLUDED,
                   source="factory", factory="0x" + "5" * 40)
    assert deployment_method(d, bsc) == ("Launchpad", "Four.meme (identified by address suffix)")
    d.factory = "0x5c952063c7fc8610ffdb798152d69f0b9550762b"
    assert deployment_method(d, bsc) == ("Launchpad", "Four.meme")
    d.source, d.factory = "direct", None
    assert deployment_method(d, bsc) == ("Traditional", None)


async def test_base_launchpads_zora_and_bankr():
    """Base: Zora coins (tx sent to the Zora factory) and Bankr tokens (minted into the Doppler Airlock
    through a router that is not in the list) are both labelled with their launchpad."""
    watch = [("Zora Frog", "ZFROG", "base"), ("Bankr Bot", "BNKRB", "any")]
    async with evm_env("base", watch) as (chain, mon, disp, db, bot, ccfg):
        tx, addr, logs = via_launchpad(chain, "0x777777751622c0d3258f214f9df38e35bf45baf3", "0x" + "51" * 20,
                                       "0x" + "61" * 32, ("Zora Frog", "ZFROG", 18, 10 ** 27))
        await chain.mine([tx], logs)
        t = await team_got(bot, addr, 0)
        assert "Launchpad Name:</b> Zora" in t and "Network:</b> 🔵 Base" in t
        router = "0x" + "5e" * 20
        token = "0x" + "52" * 20
        chain.tokens[token] = ("Bankr Bot", "BNKRB", 18, 10 ** 27)
        chain.code[token] = len(chain.blocks)
        tx = {"hash": "0x" + "62" * 32, "from": DEPLOYER, "to": router, "nonce": "0x2", "input": "0x12345678"}
        await chain.mine([tx], [mint_log(token, BANKR_AIRLOCK, "0x" + "62" * 32)])
        t = await team_got(bot, token, 3)
        assert "Launchpad Name:</b> Bankr (Doppler)" in t and "Name match + Ticker match" in t
