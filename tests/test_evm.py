import asyncio
import contextlib
import time

import pytest

from dabot.config import ChainConfig, Config
from dabot.db import Database
from dabot.dispatcher import Dispatcher
from dabot.evmutil import TRANSFER_TOPIC, ZERO_TOPIC, create_address
from dabot.models import ChainState, Stage
from dabot.monitors.evm import EvmMonitor
from tests.mockchain import FakeBot, MockEvm, MockHttp

DEPLOYER = "0x" + "ab" * 20
FACTORY = "0x" + "fa" * 20
TO_TOPIC = "0x" + "0" * 24 + DEPLOYER[2:]
ERC20_INIT = "0x6080" + "95d89b41" + "313ce567" + "a9059cbb"


async def wait_for(cond, timeout=8.0):
    t0 = time.time()
    while time.time() - t0 < timeout:
        if cond():
            return
        await asyncio.sleep(0.05)
    raise AssertionError("condition not met in time")


@contextlib.asynccontextmanager
async def harness(mode="lean", ws=True, confirm="depth:2", chain_id=56, settings=None, watch=()):
    chain = MockEvm(chain_id=chain_id)
    http = None
    url = await chain.start()
    http_url = None
    if not ws:
        http = MockHttp(lambda m, p: chain.handle(m, p))
        http_url = await http.start()
    ccfg = ChainConfig(key="bsc", type="evm", name="BNB Smart Chain", short="BSC", explorer="https://bscscan.com",
                       chain_id=56, wss=[url] if ws else [], http=[http_url] if http_url else [], block_time=0.2,
                       confirm=confirm, pending=True, poll_interval=0.1, stall_timeout=30, mode=mode)
    cfg = Config(bot_token="x", admin_ids=[42], alert_chat_ids=[], db_path=":memory:", chains={"bsc": ccfg})
    db = Database(":memory:")
    await db.open()
    for k, v in (settings or {}).items():
        await db.set_setting(k, v)
    for w in watch:
        await db.add_watch(*w)
    disp = Dispatcher(cfg, db)
    await disp.load()
    bot = FakeBot()
    disp.start(bot)
    mon = EvmMonitor(ccfg, disp, db)
    try:
        yield chain, mon, disp, db, bot
    finally:
        await mon.stop()
        await disp.stop()
        await db.close()
        await chain.stop()
        if http:
            await http.stop()


def deploy(chain: MockEvm, nonce: int, h: str, token=("Moon Token", "MOON", 18, 10 ** 27)):
    addr = create_address(DEPLOYER, nonce)
    tx = {"hash": h, "from": DEPLOYER, "to": None, "nonce": hex(nonce), "input": ERC20_INIT, "_creates": addr}
    if token:
        chain.tokens[addr] = token
    mint_log = {"address": addr, "topics": [TRANSFER_TOPIC, ZERO_TOPIC, TO_TOPIC], "transactionHash": h}
    return tx, addr, [mint_log] if token else []


@pytest.mark.parametrize("mode", ["lean", "full"])
async def test_direct_deploy_pending_included_confirmed(mode):
    async with harness(mode) as (chain, mon, disp, db, bot):
        mon.start()
        await wait_for(lambda: mon.status.state == ChainState.ONLINE)
        await wait_for(lambda: len(chain.subs) >= 2)
        tx, addr, logs = deploy(chain, 7, "0x" + "11" * 32)
        await chain.broadcast_pending(dict(tx))
        await wait_for(lambda: len(bot.sent) == 1)
        assert "PENDING" in bot.sent[0]["text"] and addr in bot.sent[0]["text"] and "predicted" in bot.sent[0]["text"]
        assert "CONFIRMED" not in bot.sent[0]["text"]
        await chain.mine([tx], logs)
        await wait_for(lambda: any("IN BLOCK" in e["text"] for e in bot.edits))
        last = [e for e in bot.edits if "IN BLOCK" in e["text"]][-1]["text"]
        assert "Moon Token" in last and "$MOON" in last and "1.00B" in last and "Direct contract deployment" in last
        for _ in range(3):
            await chain.mine([])
        await wait_for(lambda: any("CONFIRMED" in e["text"] for e in bot.edits))
        assert len(bot.sent) == 1, "stage changes must edit the alert, never duplicate it"
        dep = (await db.recent_deployments())[0]
        assert dep.stage == Stage.CONFIRMED and dep.address == addr and dep.deployer == DEPLOYER


@pytest.mark.parametrize("mode", ["lean", "full"])
async def test_factory_token_detected_and_existing_token_ignored(mode):
    async with harness(mode, settings={"show_pending": "0"}) as (chain, mon, disp, db, bot):
        mon.start()
        await wait_for(lambda: mon.status.state == ChainState.ONLINE)
        await wait_for(lambda: len(chain.subs) >= 2)
        old, new = "0x" + "01" * 20, "0x" + "02" * 20
        chain.code[old] = 0
        chain.tokens[old] = ("Old", "OLD", 18, 1)
        chain.tokens[new] = ("Fresh Meme", "FRESH", 18, 10 ** 24)
        call = {"hash": "0x" + "22" * 32, "from": DEPLOYER, "to": FACTORY, "nonce": "0x1", "input": "0x01"}
        chain.code[new] = len(chain.blocks)
        logs = [{"address": a, "topics": [TRANSFER_TOPIC, ZERO_TOPIC, TO_TOPIC], "transactionHash": call["hash"]}
                for a in (old, new)]
        await chain.mine([call], logs)
        await wait_for(lambda: len(bot.sent) == 1)
        text = bot.sent[0]["text"]
        assert new in text and "FRESH" in text and "factory" in text.lower() and FACTORY in text and DEPLOYER in text
        await asyncio.sleep(0.4)
        assert len(bot.sent) == 1 and all(old not in s["text"] for s in bot.sent)


@pytest.mark.parametrize("mode", ["lean", "full"])
async def test_reconnect_and_catch_up_missed_blocks(mode):
    async with harness(mode) as (chain, mon, disp, db, bot):
        mon.start()
        await wait_for(lambda: mon.status.state == ChainState.ONLINE)
        await wait_for(lambda: len(chain.subs) >= 2)
        chain.support_pending = False
        await chain.drop_connections()
        tx, addr, logs = deploy(chain, 1, "0x" + "33" * 32, ("Gap Token", "GAP", 9, 10 ** 18))
        await chain.mine([tx], logs)     # mined while we were disconnected
        await chain.mine([])
        await wait_for(lambda: any(addr in s["text"] for s in bot.sent), timeout=15)
        assert mon.status.reconnects >= 1 and mon.status.pending_supported is False


@pytest.mark.parametrize("mode", ["lean", "full"])
async def test_http_polling_mode_and_tag_confirmation(mode):
    async with harness(mode, ws=False, confirm="tag:finalized") as (chain, mon, disp, db, bot):
        mon.start()
        await wait_for(lambda: mon.status.state == ChainState.ONLINE)
        assert mon.status.mode == "HTTP polling"
        tx, addr, logs = deploy(chain, 3, "0x" + "44" * 32, ("Polled", "POLL", 18, 10 ** 20))
        await chain.mine([tx], logs)
        await wait_for(lambda: len(bot.sent) == 1)
        for _ in range(4):
            await chain.mine([])
        await wait_for(lambda: any("CONFIRMED" in e["text"] and "finalized" in e["text"] for e in bot.edits))


async def test_full_mode_sees_plain_contracts_but_tokens_only_filters_them():
    async with harness("full", settings={"show_pending": "0"}) as (chain, mon, disp, db, bot):
        mon.start()
        await wait_for(lambda: mon.status.state == ChainState.ONLINE)
        tx, addr, logs = deploy(chain, 5, "0x" + "55" * 32, token=None)
        await chain.mine([tx], logs)
        await wait_for(lambda: mon.status.detected >= 1)
        await asyncio.sleep(0.3)
        assert bot.sent == []
        assert (await db.recent_deployments())[0].is_token is False
        # switch to all-contracts mode: a new plain contract is now alerted
        await db.set_setting("tokens_only", "0")
        await disp.reload_settings()
        tx2, addr2, _ = deploy(chain, 6, "0x" + "56" * 32, token=None)
        await chain.mine([tx2], [])
        await wait_for(lambda: any(addr2 in s["text"] and "CONTRACT" in s["text"] for s in bot.sent))


async def test_wrong_chain_id_is_rejected():
    async with harness(chain_id=1) as (chain, mon, disp, db, bot):
        mon.start()
        await wait_for(lambda: bool(mon.status.last_error and "chain id" in mon.status.last_error))
        assert mon.status.state != ChainState.ONLINE


@pytest.mark.parametrize("mode", ["lean", "full"])
async def test_watchlist_activity_and_symbol_match(mode):
    watched = "0x" + "77" * 20
    async with harness(mode, settings={"show_pending": "0", "watch_throttle_sec": "0"},
                       watch=[("Watched", "WAT", "bsc", watched), ("Future", "FUT", "bsc", None)]) as (chain, mon, disp, db, bot):
        chain.code[watched] = 0
        mon.start()
        await wait_for(lambda: mon.status.state == ChainState.ONLINE)
        await asyncio.sleep(0.3)   # let the watch subscription register
        a, b = "0x" + "0" * 24 + "aa" * 20, "0x" + "0" * 24 + "bb" * 20
        await chain.mine([], [{"address": watched, "topics": [TRANSFER_TOPIC, a, b], "transactionHash": "0x" + "66" * 32}])
        await wait_for(lambda: any("WATCHLIST ACTIVITY" in s["text"] and "1 transfer" in s["text"] for s in bot.sent), timeout=6)
        tx, addr, logs = deploy(chain, 9, "0x" + "88" * 32, ("Future Coin", "FUT", 18, 10 ** 21))
        await chain.mine([tx], logs)
        await wait_for(lambda: any("WATCHLIST MATCH" in s["text"] for s in bot.sent))
