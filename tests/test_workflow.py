"""End-to-end watchlist workflow, as the user asked for it:
add a token -> it is monitored -> matching deployment alerts -> unrelated deployments are rejected ->
remove the token -> restart the bot (watchlist persists, no repeated alerts)."""
import asyncio
import time
from types import SimpleNamespace

from dabot import tgui
from dabot.app import App
from dabot.db import Database
from dabot.dispatcher import Dispatcher
from dabot.models import Deployment, Stage
from tests.mockchain import FakeBot
from tests.test_ui import make_cfg, press, say, upd

DEPLOYER = "0x" + "de" * 20
COPYCAT = "0x" + "cc" * 20


def dep(addr_byte, name, symbol, chain="bsc", deployer=DEPLOYER, stage=Stage.INCLUDED):
    return Deployment(chain=chain, address="0x" + addr_byte * 20, tx_hash="0x" + addr_byte * 32, deployer=deployer,
                      stage=stage, block_number=10, timestamp=int(time.time()), name=name, symbol=symbol, is_token=True,
                      source="direct")


async def boot(path):
    cfg = make_cfg()
    cfg.admin_ids = [42, 77]
    db = Database(path)
    await db.open()
    disp = Dispatcher(cfg, db)
    await disp.load()
    bot = FakeBot()
    disp.start(bot)
    app = App(cfg, db, disp)
    return app, bot


async def shutdown(app):
    await app.disp.stop()
    await app.db.close()


def ctx_for(app):
    return SimpleNamespace(application=SimpleNamespace(bot_data={"app": app}), user_data={})


async def settle():
    await asyncio.sleep(0.25)


async def test_full_watchlist_workflow(tmp_path):
    path = str(tmp_path / "bot.db")
    app, bot = await boot(path)
    ctx, log = ctx_for(app), []
    try:
        # 1) add a token via the menu (name + ticker)
        await press(ctx, log, "w:add")
        await press(ctx, log, "w:addc:any")
        await say(ctx, log, "Robin Hood Coin")
        await say(ctx, log, "RHC")
        assert [w["symbol"] for w in await app.db.list_watch(user_id=42)] == ["RHC"]

        # 2) unrelated deployments are rejected
        await app.disp.on_deployment(dep("01", "Random Dog", "RDOG"))
        await app.disp.on_deployment(dep("02", "Totally Different", "RHX"))     # neither name nor ticker
        await app.disp.on_deployment(dep("04", "Robin Hood Coin", "RHC", stage=Stage.PENDING))  # mempool only
        await settle()
        assert bot.sent == []

        # 3) a matching deployment alerts instantly, only to the user who added it
        await app.disp.on_deployment(dep("05", "Robin Hood Coin", "rhc"))
        await settle()
        assert len(bot.sent) == 1 and bot.sent[0]["chat_id"] == 42
        t = bot.sent[0]["text"]
        assert "NEW TOKEN DEPLOYMENT DETECTED" in t and "0x" + "05" * 20 in t and DEPLOYER in t
        # the pending one that later lands in a block also alerts (now it is a real deployment)
        await app.disp.on_deployment(dep("04", "Robin Hood Coin", "RHC", stage=Stage.INCLUDED))
        await settle()
        assert len(bot.sent) == 2
        # name-only and ticker-only matches alert too (OR rule); the counts below account for them
        await app.disp.on_deployment(dep("02", "Totally Different", "RHX", stage=Stage.CONFIRMED))  # still neither
        await settle()
        assert len(bot.sent) == 2
        # confirmation of an already-alerted deployment does not alert again
        await app.disp.on_deployment(dep("05", "Robin Hood Coin", "RHC", stage=Stage.CONFIRMED))
        await settle()
        assert len(bot.sent) == 2

        # 4) "Only this deployer" lock: copycats from other wallets are ignored afterwards
        w = (await app.db.list_watch(user_id=42))[0]
        dep5 = next(d for d in await app.db.recent_deployments(limit=50) if d.address == "0x" + "05" * 20)
        ans = await press(ctx, log, f"wd:{w['id']}:{dep5.id}")
        assert "Locked" in ans[0]
        await app.disp.on_deployment(dep("06", "Robin Hood Coin", "RHC", deployer=COPYCAT))
        await settle()
        assert len(bot.sent) == 2
        await app.disp.on_deployment(dep("07", "Robin Hood Coin", "RHC"))     # real deployer again
        await settle()
        assert len(bot.sent) == 3

        # 5) a second user has an independent watchlist and only gets their own alerts
        u77 = ctx_for(app)
        await tgui.on_callback(upd(log, data="w:addc:any", uid=77), u77)
        await tgui.on_text(upd(log, text="Core Cat", uid=77), u77)
        await tgui.on_text(upd(log, text="CCAT", uid=77), u77)
        assert [w["symbol"] for w in await app.db.list_watch(user_id=77)] == ["CCAT"]
        assert [w["symbol"] for w in await app.db.list_watch(user_id=42)] == ["RHC"]
        await app.disp.on_deployment(dep("08", "Core Cat", "CCAT", chain="core"))
        await settle()
        assert bot.sent[-1]["chat_id"] == 77 and len(bot.sent) == 4

        # 6) adding a token that was deployed minutes ago reports it right away
        await app.disp.on_deployment(dep("09", "Late Frog", "LFROG", chain="solana", deployer="Payer1111"))
        await settle()
        assert len(bot.sent) == 4
        await press(ctx, log, "w:add")
        await press(ctx, log, "w:addc:any")
        await say(ctx, log, "Late Frog")
        await say(ctx, log, "LFROG")
        await settle()
        assert len(bot.sent) == 5 and "Late Frog" in bot.sent[-1]["text"] and bot.sent[-1]["chat_id"] == 42

        # 7) remove a token: no more alerts for it
        await press(ctx, log, f"w:d:{w['id']}")
        await press(ctx, log, f"w:dd:{w['id']}")
        await app.disp.on_deployment(dep("0a", "Robin Hood Coin", "RHC"))
        await settle()
        assert len(bot.sent) == 5
    finally:
        await shutdown(app)

    # 8) restart: watchlists come back from the database, monitoring resumes, no repeated alerts
    app, bot = await boot(path)
    try:
        assert [w["symbol"] for w in await app.db.list_watch(user_id=42)] == ["LFROG"]
        assert [w["symbol"] for w in await app.db.list_watch(user_id=77)] == ["CCAT"]
        await app.disp.on_deployment(dep("08", "Core Cat", "CCAT", chain="core", stage=Stage.CONFIRMED))  # already alerted
        await settle()
        assert bot.sent == []
        await app.disp.on_deployment(dep("0b", "Core Cat", "CCAT", chain="bsc"))   # new deployment after restart
        await settle()
        assert len(bot.sent) == 1 and bot.sent[0]["chat_id"] == 77
    finally:
        await shutdown(app)


async def test_old_database_is_migrated(tmp_path):
    import aiosqlite
    path = str(tmp_path / "old.db")
    async with aiosqlite.connect(path) as c:
        await c.execute("CREATE TABLE watch_tokens (id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL, symbol TEXT NOT NULL, "
                        "chain TEXT NOT NULL, address TEXT, created_at REAL NOT NULL, last_activity_at REAL)")
        await c.execute("INSERT INTO watch_tokens(name, symbol, chain, created_at) VALUES ('Old One','OLD','bsc',1)")
        await c.commit()
    app, bot = await boot(path)
    try:
        w = (await app.db.list_watch(user_id=42))[0]
        assert w["user_id"] is None and w["deployer"] is None   # legacy rows go to all admins
        await app.disp.on_deployment(dep("0c", "Old One", "OLD"))
        await settle()
        assert sorted(s["chat_id"] for s in bot.sent) == [42, 77]
    finally:
        await shutdown(app)
