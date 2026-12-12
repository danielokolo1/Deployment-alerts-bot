import time
from html.parser import HTMLParser
from types import SimpleNamespace

import pytest
from telegram.ext import ApplicationHandlerStop

from dabot import tgui
from dabot.app import App
from dabot.config import ChainConfig, Config
from dabot.db import Database
from dabot.dispatcher import Dispatcher
from dabot.models import Deployment, Stage
from dabot.reminders import check_launchpads
from tests.mockchain import FakeBot

ALLOWED = {"b", "i", "code", "a", "pre", "u", "s"}


class TgHtml(HTMLParser):
    def __init__(self):
        super().__init__()
        self.stack = []

    def handle_starttag(self, tag, attrs):
        assert tag in ALLOWED, f"tag <{tag}> not allowed by Telegram"
        self.stack.append(tag)

    def handle_endtag(self, tag):
        assert self.stack and self.stack[-1] == tag, f"unbalanced </{tag}>"
        self.stack.pop()


def check_html(text):
    p = TgHtml()
    p.feed(text)
    p.close()
    assert not p.stack, f"unclosed tags {p.stack}"
    assert len(text) <= 4096


def check_kb(kb):
    if kb is None:
        return
    for row in kb.inline_keyboard:
        for b in row:
            assert b.text
            if b.callback_data:
                assert len(b.callback_data.encode()) <= 64, b.callback_data


class Chat:
    def __init__(self, log):
        self.log = log
        self.type = "private"

    async def send_message(self, text, **kw):
        check_html(text) if kw.get("parse_mode") else None
        check_kb(kw.get("reply_markup"))
        self.log.append(("send", text, kw.get("reply_markup")))


class Query:
    def __init__(self, data, log):
        self.data = data
        self.log = log
        self.answers = []

    async def edit_message_text(self, text, **kw):
        check_html(text)
        check_kb(kw.get("reply_markup"))
        self.log.append(("edit", text, kw.get("reply_markup")))

    async def answer(self, text=None, **kw):
        self.answers.append(text)


def make_cfg():
    chains = {
        "bsc": ChainConfig(key="bsc", type="evm", name="BNB Smart Chain", short="BSC", explorer="https://bscscan.com", chain_id=56),
        "solana": ChainConfig(key="solana", type="solana", name="Solana", short="SOL", explorer="https://solscan.io", pumpportal="wss://x"),
        "ethereum": ChainConfig(key="ethereum", type="evm", name="Ethereum", short="ETH", explorer="https://etherscan.io", chain_id=1),
        "robinhood": ChainConfig(key="robinhood", type="evm", name="Robinhood Chain", short="RH", explorer="https://robinhoodchain.blockscout.com", chain_id=4663),
        "core": ChainConfig(key="core", type="evm", name="Core Chain", short="CORE", explorer="https://scan.coredao.org", chain_id=1116),
        "base": ChainConfig(key="base", type="evm", name="Base", short="BASE", explorer="https://basescan.org", chain_id=8453),
    }
    for c in chains.values():
        c.enabled = False      # don't start network monitors in UI tests
    return Config(bot_token="x", admin_ids=[42], alert_chat_ids=[], db_path=":memory:", chains=chains)


@pytest.fixture
async def env():
    cfg = make_cfg()
    db = Database(":memory:")
    await db.open()
    disp = Dispatcher(cfg, db)
    await disp.load()
    bot = FakeBot()
    disp.start(bot)
    app = App(cfg, db, disp)
    ctx = SimpleNamespace(application=SimpleNamespace(bot_data={"app": app}), user_data={})
    log = []
    yield app, ctx, log, bot
    await disp.stop()
    await db.close()


def upd(log, data=None, text=None, uid=42, username=None, args=None):
    return SimpleNamespace(
        callback_query=Query(data, log) if data is not None else None,
        effective_chat=Chat(log),
        effective_user=SimpleNamespace(id=uid, username=username),
        effective_message=SimpleNamespace(text=text, reply_text=Chat(log).send_message),
    )


async def press(ctx, log, data):
    u = upd(log, data=data)
    await tgui.on_callback(u, ctx)
    return u.callback_query.answers


async def say(ctx, log, text):
    await tgui.on_text(upd(log, text=text), ctx)


async def test_auth_blocks_strangers(env):
    app, ctx, log, bot = env
    with pytest.raises(ApplicationHandlerStop):
        await tgui.auth_gate(upd(log, text="hi", uid=999), ctx)
    assert "private" in log[-1][1]
    await tgui.auth_gate(upd(log, text="hi", uid=42), ctx)   # admin passes


async def test_all_screens_render(env):
    app, ctx, log, bot = env
    await app.db.upsert_deployment(Deployment(chain="bsc", address="0x" + "1" * 40, tx_hash="0x" + "2" * 64,
                                              deployer="0x" + "3" * 40, stage=Stage.INCLUDED, block_number=5,
                                              timestamp=int(time.time()), name="A <b>&", symbol="A", is_token=True))
    await app.db.log_error("bsc", "boom <x>")
    for s in ("main", "watch", "lp", "chains", "settings", "status"):
        await press(ctx, log, f"m:{s}")
    await press(ctx, log, "d:r:all")
    await press(ctx, log, "d:r:bsc")
    await press(ctx, log, "d:v:1")
    assert any("A &lt;b&gt;&amp;" in t for _, t, _ in log)
    for cmd in ("watch", "lp", "chains", "settings", "status"):
        await tgui.cmd_screen(cmd)(upd(log), ctx)
    await tgui.cmd_start(upd(log), ctx)
    await tgui.cmd_help(upd(log), ctx)


async def test_watchlist_add_edit_remove(env):
    app, ctx, log, bot = env
    await press(ctx, log, "w:add")
    await press(ctx, log, "w:addc:any")
    await say(ctx, log, "Pepe Coin")
    await say(ctx, log, "$pepe")
    w = (await app.db.list_watch())[0]
    assert (w["name"], w["symbol"], w["chain"], w["user_id"]) == ("Pepe Coin", "PEPE", "any", 42)
    assert "Added" in log[-1][1] and "Monitoring" in log[-1][1]
    # duplicate (case / $ / spacing differences) is not added twice
    await press(ctx, log, "w:add")
    await press(ctx, log, "w:addc:any")
    await say(ctx, log, "pepe coin")
    await say(ctx, log, "PEPE")
    assert len(await app.db.list_watch()) == 1 and "already" in log[-1][1]
    # list shows name, ticker, status, date added
    await press(ctx, log, "m:watch")
    t = log[-1][1]
    assert "Pepe Coin" in t and "$PEPE" in t and "🟢 Monitoring" in t and "added 20" in t and "Any chain" in t
    # edit ticker
    await press(ctx, log, f"w:e:{w['id']}:symbol")
    await say(ctx, log, "PEPE2")
    assert (await app.db.get_watch(w["id"]))["symbol"] == "PEPE2"
    # contract address needs a chain first
    ans = await press(ctx, log, f"w:e:{w['id']}:address")
    assert "chain first" in ans[0]
    await press(ctx, log, f"w:e:{w['id']}:chain")
    assert any(b.callback_data == "f:ch:any" for row in log[-1][2].inline_keyboard for b in row)
    await press(ctx, log, "f:ch:bsc")
    await press(ctx, log, f"w:e:{w['id']}:address")
    await say(ctx, log, "not-an-address")
    assert "doesn't look like" in log[-1][1]
    await say(ctx, log, "0x" + "AB" * 20)
    assert app.disp.watched_addresses("bsc") == {"0x" + "ab" * 20}
    # deployer lock
    await press(ctx, log, f"w:e:{w['id']}:deployer")
    await say(ctx, log, "0x" + "CD" * 20)
    assert (await app.db.get_watch(w["id"]))["deployer"] == "0x" + "cd" * 20
    # back to any chain keeps the EVM addresses (still valid formats)
    await press(ctx, log, f"w:e:{w['id']}:chain")
    await press(ctx, log, "f:ch:any")
    assert (await app.db.get_watch(w["id"]))["chain"] == "any"
    # remove
    await press(ctx, log, f"w:d:{w['id']}")
    await press(ctx, log, f"w:dd:{w['id']}")
    assert await app.db.list_watch() == []
    # cancel mid-flow
    await press(ctx, log, "w:add")
    await press(ctx, log, "w:addc:any")
    await press(ctx, log, "f:cancel")
    assert "flow" not in ctx.user_data


async def test_launchpad_crud_status_and_reminders(env):
    app, ctx, log, bot = env
    await press(ctx, log, "lp:add")
    await say(ctx, log, "MoonPad")
    await press(ctx, log, "f:ch:ethereum")
    await say(ctx, log, "moonpad.io")
    await say(ctx, log, "@moonpad")
    await say(ctx, log, "next tuesday")
    assert "date" in log[-1][1].lower()
    soon = time.strftime("%Y-%m-%d %H:%M", time.gmtime(time.time() + 1800))
    await say(ctx, log, soon)
    await press(ctx, log, "f:st:Upcoming")
    await press(ctx, log, "f:skip")                       # notes
    await say(ctx, log, "0x" + "cd" * 20)                 # watch address
    lp = (await app.db.list_launchpads())[0]
    assert lp["website"] == "https://moonpad.io" and lp["twitter"] == "https://x.com/moonpad"
    assert lp["status"] == "Upcoming" and lp["watch_address"] == "0x" + "cd" * 20 and lp["launch_at"]
    # reminder: within 1h -> one 1h reminder, not repeated
    await check_launchpads(app.disp)
    await check_launchpads(app.disp)
    import asyncio
    await asyncio.sleep(0.2)
    assert sum("Launch in" in s["text"] for s in bot.sent) == 1
    # edit notes, clear with '-'
    await press(ctx, log, f"lp:e:{lp['id']}:notes")
    await say(ctx, log, "Whitelist only")
    assert (await app.db.get_launchpad(lp["id"]))["notes"] == "Whitelist only"
    await press(ctx, log, f"lp:e:{lp['id']}:notes")
    await say(ctx, log, "-")
    assert (await app.db.get_launchpad(lp["id"]))["notes"] is None
    # auto-live when the watched address deploys
    await app.disp.on_deployment(Deployment(chain="ethereum", address="0x" + "9" * 40, tx_hash="0x1",
                                            deployer="0x" + "cd" * 20, stage=Stage.INCLUDED, name="X", symbol="X", is_token=True))
    assert (await app.db.get_launchpad(lp["id"]))["status"] == "Live"
    await asyncio.sleep(0.3)
    assert any("LAUNCHPAD IS LIVE" in s["text"] for s in bot.sent)
    # manual status change notifies
    await press(ctx, log, f"lp:s:{lp['id']}:Completed")
    await asyncio.sleep(0.3)
    assert any("to <b>Completed</b>" in s["text"] for s in bot.sent)
    await press(ctx, log, f"lp:d:{lp['id']}")
    await press(ctx, log, f"lp:dd:{lp['id']}")
    assert await app.db.list_launchpads() == []


async def test_settings_toggles_timezone_and_quick_watch(env):
    app, ctx, log, bot = env
    assert app.disp.on("alerts_enabled")
    await press(ctx, log, "s:t:alerts_enabled:settings")
    assert not app.disp.on("alerts_enabled")
    await press(ctx, log, "s:t:alerts_enabled:settings")
    await press(ctx, log, "s:thr")
    assert app.disp.s("watch_throttle_sec") == "300"
    await press(ctx, log, "s:tz")
    await say(ctx, log, "Mars/Base")
    assert "Unknown" in log[-1][1]
    await say(ctx, log, "Africa/Lagos")
    assert app.disp.s("timezone") == "Africa/Lagos"
    stored, *_ = await app.db.upsert_deployment(Deployment(chain="core", address="0x" + "5" * 40, tx_hash="0x9",
                                                            deployer=None, stage=Stage.INCLUDED, symbol="cc", name="Core Cat"))
    ans = await press(ctx, log, f"qw:{stored.id}")
    assert "Added" in ans[0]
    ans = await press(ctx, log, f"qw:{stored.id}")
    assert "Already" in ans[0]
    # chain monitor toggle persists
    await press(ctx, log, "c:t:bsc")
    assert app.disp.s("chain_bsc_enabled") == "1"  # config-disabled chain: setting flips, monitor stays off
    assert not app.monitors["bsc"].running


async def test_alert_message_is_valid_html():
    from dabot.fmt import format_deployment
    cfg = make_cfg()
    for st in Stage:
        d = Deployment(chain="solana", address="Mint<>", tx_hash="sig&", deployer="Dep", stage=st, block_number=3,
                       timestamp=int(time.time()), name="N<i>", symbol="S&", is_token=True, source="pump.fun",
                       confirm_note="note <x>")
        check_html(format_deployment(d, cfg.chains["solana"], "Africa/Lagos"))


async def test_check_command(env):
    app, ctx, log, bot = env
    await app.db.add_watch("Baby Peppin", "PEPPIN", "any", None, user_id=42)
    await app.disp.reload_watch()
    await app.db.upsert_deployment(Deployment(chain="bsc", address="0x" + "7" * 36 + "8888", tx_hash="0x" + "2" * 64,
                                              deployer="0x" + "3" * 40, stage=Stage.INCLUDED, name="Baby Peppin",
                                              symbol="BP", is_token=True, source="factory",
                                              factory="0xe2ce6ab80874fa9fa2aae65d277dd6b8e65c9de0"))
    c = SimpleNamespace(**vars(ctx), args=["0x" + "7" * 36 + "8888"])
    await tgui.cmd_check(upd(log), c)
    t = log[-1][1]
    assert "saw this token" in t and "Launchpad · Flap" in t and "Name match" in t
    c = SimpleNamespace(**vars(ctx), args=["0x" + "9" * 40])
    await tgui.cmd_check(upd(log), c)
    assert "has not seen" in log[-1][1]
