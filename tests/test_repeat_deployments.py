"""Every new deployment of a watched name/ticker alerts, no matter how often it was deployed before.

1-4  add a watch entry, deploy matching tokens again and again: every distinct deployment alerts
5    on every supported chain (BSC, Core, Ethereum, Robinhood, Base, Solana)
6    traditional and launchpad deployments
7    restart: deployments made while the bot was down are replayed, entries stay active
plus: lost WebSocket notifications are recovered by the block sweep / Solana replay, the exact same
deployment is never alerted twice, and old deployer locks no longer hide deployments.
"""
import asyncio
import time

import pytest
from solders.keypair import Keypair

from dabot.config import ChainConfig, Config
from dabot.db import Database
from dabot.dispatcher import Dispatcher
from dabot.models import ChainState
from dabot.monitors.evm import EvmMonitor
from dabot.monitors.solana import PUMP_MINT_AUTHORITY, SolanaMonitor
from tests.mockchain import FakeBot, MockEvm, MockHttp, MockSolana
from tests.test_deploy_methods import (CHAINS, LAUNCHPAD_OF, TEAM, evm_env, traditional, via_launchpad, wait_for)
from tests.test_solana import pump_event

EVM_KEYS = ["bsc", "core", "ethereum", "robinhood", "base"]


def alerts_for(bot, addr):
    return [s for s in bot.sent if addr in s["text"]]


async def all_got(bot, addrs, timeout=20):
    await wait_for(lambda: all(len(alerts_for(bot, a)) >= len(TEAM) for a in addrs), timeout)
    await asyncio.sleep(0.3)
    for a in addrs:
        assert sorted(s["chat_id"] for s in alerts_for(bot, a)) == TEAM, a


@pytest.mark.parametrize("key", EVM_KEYS)
async def test_same_token_deployed_many_times_alerts_every_time(key):
    async with evm_env(key, [("Baby Peppin", "PEPPIN", "any")]) as (chain, mon, disp, db, bot, ccfg):
        pad, pad_name = LAUNCHPAD_OF[key]
        addrs = []
        for i in range(6):
            meta = ("Baby Peppin", "PEPPIN", 18, 10 ** 27)
            h = "0x" + f"{0x50 + i:02x}" * 32
            if i % 2 == 0:      # traditional deployment
                tx, addr, logs = traditional(chain, 10 + i, h, meta)
            else:               # launchpad deployment
                tx, addr, logs = via_launchpad(chain, pad, "0x" + f"{0xa0 + i:02x}" * 19 + "88", h, meta)
            await chain.mine([tx], logs)
            addrs.append(addr)
        await all_got(bot, addrs)
        assert len(bot.sent) == 6 * len(TEAM)                     # one alert per deployment per person
        texts = [alerts_for(bot, a)[0]["text"] for a in addrs]
        assert all("Name match + Ticker match" in t for t in texts)
        assert sum("📜 Traditional" in t for t in texts) == 3 and sum(f"Launchpad Name:</b> {pad_name}" in t for t in texts) == 3
        # the watch entry is still there and active after six alerts
        assert len(await db.list_watch()) == 1


async def test_lost_websocket_logs_are_recovered_by_block_sweep():
    async with evm_env("bsc", [("Moon Dog", "MDOG", "bsc")]) as (chain, mon, disp, db, bot, ccfg):
        mon.sweep_every, mon.sweep_lag = 0.3, 0
        chain.mute_logs = True          # the endpoint silently stops sending log notifications
        addrs = []
        for i in range(3):
            tx, addr, logs = traditional(chain, 20 + i, "0x" + f"{0x70 + i:02x}" * 32, ("Moon Dog", "MDOG", 18, 10 ** 24))
            await chain.mine([tx], logs)
            addrs.append(addr)
        await all_got(bot, addrs)
        # notifications come back: sweep + live stream report the same deployments, still one alert each
        chain.mute_logs = False
        tx, addr, logs = traditional(chain, 30, "0x" + "7f" * 32, ("Moon Dog", "MDOG", 18, 10 ** 24))
        await chain.mine([tx], logs)
        await all_got(bot, [addr])
        await asyncio.sleep(1.0)        # let the sweeper pass over these blocks again
        assert len(bot.sent) == 4 * len(TEAM)


async def test_restart_replays_deployments_made_while_down(tmp_path):
    path = str(tmp_path / "bot.db")
    chain = MockEvm(chain_id=8453)
    url = await chain.start()
    ccfg = ChainConfig(key="base", type="evm", name="Base", short="BASE", explorer="https://basescan.org", chain_id=8453,
                       wss=[url], block_time=0.2, confirm="depth:2", pending=False, stall_timeout=30, mode="lean")
    cfg = Config(bot_token="x", admin_ids=[42], alert_chat_ids=[], db_path=path, chains={"base": ccfg})

    async def boot():
        db = Database(path)
        await db.open()
        disp = Dispatcher(cfg, db)
        await disp.load()
        disp.share_ids = [501, 502]
        bot = FakeBot()
        disp.start(bot)
        mon = EvmMonitor(ccfg, disp, db)
        mon.start()
        await wait_for(lambda: mon.status.state == ChainState.ONLINE and len(chain.subs) >= 2)
        return db, disp, bot, mon

    async def down(db, disp, mon):
        await asyncio.sleep(1.2)        # cursor is saved every few seconds
        await mon.stop()
        await disp.stop()
        await db.close()

    try:
        db, disp, bot, mon = await boot()
        await db.add_watch("Frog Base", "FROGB", "base", None, user_id=42)
        await disp.reload_watch()
        await asyncio.sleep(0.3)
        tx, a1, logs = traditional(chain, 1, "0x" + "91" * 32, ("Frog Base", "FROGB", 18, 10 ** 24))
        await chain.mine([tx], logs)
        await all_got(bot, [a1])
        for _ in range(8):
            await chain.mine()
        await asyncio.sleep(5.5)
        await down(db, disp, mon)

        # bot is down (restart / update): two more deployments of the same token
        missed = []
        for i in range(2):
            tx, a, logs = traditional(chain, 2 + i, "0x" + f"{0x92 + i:02x}" * 32, ("Frog Base", "FROGB", 18, 10 ** 24))
            await chain.mine([tx], logs)
            missed.append(a)
        for _ in range(3):
            await chain.mine()

        db, disp, bot, mon = await boot()
        await all_got(bot, missed)      # replayed from the saved block, watch entry still active
        assert not alerts_for(bot, a1)  # the one alerted before the restart is not repeated
        tx, a4, logs = traditional(chain, 4, "0x" + "95" * 32, ("Frog Base", "FROGB", 18, 10 ** 24))
        await chain.mine([tx], logs)
        await all_got(bot, [a4])        # live monitoring continues after the restart
        assert len(bot.sent) == 3 * len(TEAM)
        await mon.stop()
        await disp.stop()
        await db.close()
    finally:
        await chain.stop()


# ------------------------------------------------------------------ Solana
async def sol_boot(path, sol, ws_url, http_url):
    c = ChainConfig(key="solana", type="solana", name="Solana", short="SOL", explorer="https://solscan.io",
                    wss=[ws_url], http=[http_url], block_time=0.4, confirm="commitment:confirmed", mode="launchpads",
                    stall_timeout=30, workers=2)
    cfg = Config(bot_token="x", admin_ids=[42], alert_chat_ids=[], db_path=path, chains={"solana": c})
    db = Database(path)
    await db.open()
    disp = Dispatcher(cfg, db)
    await disp.load()
    disp.share_ids = [501, 502]
    bot = FakeBot()
    disp.start(bot)
    mon = SolanaMonitor(c, disp, db)
    mon.sweep_every = 0.3
    mon.start()
    await wait_for(lambda: mon.status.state == ChainState.ONLINE and len([s for s in sol.subs.values() if s[0] in sol.conns]) >= 3)
    return db, disp, bot, mon


def pump_tx(sol, name, symbol, n):
    mint, user = Keypair().pubkey(), Keypair().pubkey()
    sig = f"PumpSig{n:04d}"
    logs = ["Program log: Instruction: Create", pump_event(name, symbol, mint, user)]
    sol.txs[sig] = {"slot": 3000 + n, "blockTime": int(time.time()), "meta": {"logMessages": logs, "innerInstructions": []},
                    "transaction": {"message": {"accountKeys": [{"pubkey": str(user)}], "instructions": []}}}
    sol.sig_log.append((PUMP_MINT_AUTHORITY, sig))
    return sig, str(mint), logs


async def test_solana_repeats_lost_notifications_and_restart(tmp_path):
    path = str(tmp_path / "sol.db")
    sol = MockSolana()
    ws_url = await sol.start()
    http = MockHttp(sol.handle_http)
    http_url = await http.start()
    try:
        db, disp, bot, mon = await sol_boot(path, sol, ws_url, http_url)
        await db.add_watch("Pump Frog", "PFROG", "solana", None, user_id=42)
        await disp.reload_watch()
        pump_tx(sol, "Old Thing", "OLD", 0)            # before the first sweep: not replayed (no history)
        await asyncio.sleep(0.8)
        # 1-4) the same name/ticker launched 5 times on pump.fun: 5 alerts
        mints = []
        for i in range(1, 6):
            sig, mint, logs = pump_tx(sol, "Pump Frog", "PFROG", i)
            await sol.logs(PUMP_MINT_AUTHORITY, "processed", sig, logs)
            await sol.logs(PUMP_MINT_AUTHORITY, "confirmed", sig, logs)
            mints.append(mint)
        await all_got(bot, mints)
        # notifications lost (WebSocket hiccup): recovered by the replay sweep
        lost = [pump_tx(sol, "Pump Frog", "PFROG", 10 + i)[1] for i in range(2)]
        await all_got(bot, lost)
        assert mon.replayed == 2
        assert len(bot.sent) == 7 * len(TEAM)
        await asyncio.sleep(0.5)
        await mon.stop()
        await disp.stop()
        await db.close()

        # 7) launched while the bot was down
        down = [pump_tx(sol, "Pump Frog", "PFROG", 20 + i)[1] for i in range(2)]
        db, disp, bot, mon = await sol_boot(path, sol, ws_url, http_url)
        await all_got(bot, down)
        assert len(bot.sent) == 2 * len(TEAM)              # nothing from before the restart is repeated
        await mon.stop()
        await disp.stop()
        await db.close()
    finally:
        await sol.stop()
        await http.stop()


async def test_old_deployer_locks_are_removed(tmp_path):
    path = str(tmp_path / "lock.db")
    db = Database(path)
    await db.open()
    wid = await db.add_watch("Baby Peppin", "PEPPIN", "bsc", None, user_id=42, deployer="0x" + "11" * 20)
    cfg = Config(bot_token="x", admin_ids=[42], alert_chat_ids=[], db_path=path, chains={})
    disp = Dispatcher(cfg, db)
    await disp.load()
    w = await db.get_watch(wid)
    assert not w.get("deployer")
    # set again on purpose afterwards (manual edit): kept, the cleanup only runs once
    await db.update_watch(wid, "deployer", "0x" + "22" * 20)
    disp2 = Dispatcher(cfg, db)
    await disp2.load()
    assert (await db.get_watch(wid))["deployer"] == "0x" + "22" * 20
    await db.close()


def test_every_chain_is_covered():
    assert set(EVM_KEYS) <= set(CHAINS) and set(EVM_KEYS) <= set(LAUNCHPAD_OF)
