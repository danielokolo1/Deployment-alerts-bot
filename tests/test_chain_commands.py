"""Per-chain watch commands (/corewatch /bscwatch /ethwatch /solwatch), grouped /mywatchlist,
address-based identification, shared alert receivers (/share) and recovery after restart."""
import time
from types import SimpleNamespace

import pytest
from telegram.ext import ApplicationHandlerStop

from dabot import tgui
from dabot.models import Deployment, Stage
from tests.test_ui import upd
from tests.test_workflow import boot, ctx_for, settle, shutdown

DEP = "0x" + "de" * 20
CHAINS = {"corewatch": ("core", "Core Chain"), "bscwatch": ("bsc", "BSC / BEP20"),
          "ethwatch": ("ethereum", "Ethereum"), "solwatch": ("solana", "Solana")}


def d(chain, addr, name, symbol, deployer=DEP, stage=Stage.INCLUDED):
    return Deployment(chain=chain, address=addr, tx_hash="tx" + addr[-6:], deployer=deployer, stage=stage, block_number=1,
                      timestamp=int(time.time()), name=name, symbol=symbol, is_token=True, source="direct")


async def cmd(app, ctx, log, name, uid=42, args=None, username=None):
    u = upd(log, uid=uid, username=username)
    c = ctx if args is None else SimpleNamespace(**vars(ctx), args=args)
    if name in tgui.WATCH_COMMANDS:
        await tgui.cmd_chainwatch(tgui.WATCH_COMMANDS[name])(u, c)
    elif name == "mywatchlist":
        await tgui.cmd_screen("watch")(u, c)
    elif name == "share":
        await tgui.cmd_share(u, c)
    elif name == "unshare":
        await tgui.cmd_unshare(u, c)


async def say(ctx, log, text, uid=42):
    await tgui.on_text(upd(log, text=text, uid=uid), ctx)


async def test_four_chain_commands_monitor_only_their_chain(tmp_path):
    path = str(tmp_path / "bot.db")
    app, bot = await boot(path)
    app.cfg.admin_ids = [42]
    ctx, log = ctx_for(app), []
    try:
        # register one token per command, all with the same name/ticker on purpose
        for name, (chain, label) in CHAINS.items():
            await cmd(app, ctx, log, name)
            assert label in log[-1][1] and "(1/2)" in log[-1][1]
            await say(ctx, log, "Moon Cat")
            await say(ctx, log, "MCAT")
            assert f"watching {label}" in log[-1][1]
        rows = await app.db.list_watch(user_id=42)
        assert sorted(r["chain"] for r in rows) == ["bsc", "core", "ethereum", "solana"]
        # same token on the same chain again: duplicate refused
        await cmd(app, ctx, log, "bscwatch")
        await say(ctx, log, "moon cat")
        await say(ctx, log, "$mcat")
        assert "already" in log[-1][1] and len(await app.db.list_watch(user_id=42)) == 4

        # /mywatchlist groups by chain, in order Core, BSC, Ethereum, Solana
        await cmd(app, ctx, log, "mywatchlist")
        assert log[-1][1].count("Paused (chain monitor is off)") == 4   # chains are off in this test config
        for c in app.cfg.chains.values():
            c.enabled = True                                          # (monitors are not started in tests)
        await cmd(app, ctx, log, "mywatchlist")
        t = log[-1][1]
        pos = [t.index(label) for _, label in CHAINS.values()]
        assert pos == sorted(pos) and t.count("Moon Cat") == 4 and t.count("🟢 Monitoring") == 4

        # each chain's deployment alerts exactly once, from that chain's watch entry
        for i, chain in enumerate(["core", "bsc", "ethereum"]):
            await app.disp.on_deployment(d(chain, "0x" + f"{i + 1:02x}" * 20, "Moon Cat", "MCAT"))
        await app.disp.on_deployment(d("solana", "MintMoonCat111", "Moon Cat", "MCAT", deployer="SolDeployer1"))
        await settle()
        assert len(bot.sent) == 4
        nets = [s["text"] for s in bot.sent]
        for label in ("Core Chain", "BNB Smart Chain", "Ethereum", "Solana"):
            assert sum(label in t for t in nets) >= 1
        assert "Mint Address" in nets[3] and "Contract Address" in nets[0]

        # a chain without a watch (Robinhood) is ignored even with same name/ticker
        await app.disp.on_deployment(d("robinhood", "0x" + "09" * 20, "Moon Cat", "MCAT"))
        await settle()
        assert len(bot.sent) == 4

        # remove only the BSC entry: other chains keep working
        bsc = next(r for r in rows if r["chain"] == "bsc")
        await tgui.on_callback(upd(log, data=f"w:dd:{bsc['id']}"), ctx)
        await app.disp.on_deployment(d("bsc", "0x" + "0b" * 20, "Moon Cat", "MCAT"))
        await app.disp.on_deployment(d("core", "0x" + "0c" * 20, "Moon Cat", "MCAT"))
        await settle()
        assert len(bot.sent) == 5 and "Core Chain" in bot.sent[-1]["text"]
    finally:
        await shutdown(app)

    # restart: the 3 remaining entries are restored and keep monitoring, no repeats
    app, bot = await boot(path)
    app.cfg.admin_ids = [42]
    try:
        assert sorted(r["chain"] for r in await app.db.list_watch(user_id=42)) == ["core", "ethereum", "solana"]
        await app.disp.on_deployment(d("core", "0x" + "0c" * 20, "Moon Cat", "MCAT", stage=Stage.CONFIRMED))
        await app.disp.on_deployment(d("ethereum", "0x" + "0e" * 20, "Moon Cat", "MCAT"))
        await settle()
        assert len(bot.sent) == 1 and "Ethereum" in bot.sent[0]["text"]
    finally:
        await shutdown(app)


async def test_contract_or_mint_address_identifies_the_token(tmp_path):
    app, bot = await boot(str(tmp_path / "a.db"))
    app.cfg.admin_ids = [42]
    ctx, log = ctx_for(app), []
    try:
        await cmd(app, ctx, log, "solwatch")
        await say(ctx, log, "Secret Launch")
        await say(ctx, log, "SL")
        w = (await app.db.list_watch(user_id=42))[0]
        await tgui.on_callback(upd(log, data=f"w:e:{w['id']}:address"), ctx)
        await say(ctx, log, "So11111111111111111111111111111111111111112")
        # deployed under a different name/ticker, but the mint address is the one you saved
        await app.disp.on_deployment(d("solana", "So11111111111111111111111111111111111111112", "Other Name", "OTH",
                                       deployer="Dep1111"))
        await settle()
        assert len(bot.sent) == 1 and "So11111111111111111111111111111111111111112" in bot.sent[0]["text"]
    finally:
        await shutdown(app)


async def test_share_alerts_with_other_users(tmp_path):
    app, bot = await boot(str(tmp_path / "s.db"))
    app.cfg.admin_ids = [42]
    ctx, log = ctx_for(app), []
    try:
        # strangers are blocked until shared
        with pytest.raises(ApplicationHandlerStop):
            await tgui.auth_gate(upd(log, text="/start", uid=501, username="BestloveB"), ctx)
        await cmd(app, ctx, log, "share", args=["@BestloveB", "@CEPHASOBEN123"])
        assert "@bestloveb" in log[-1][1] and "@cephasoben123" in log[-1][1] and "Start" in log[-1][1]
        # they press Start once: allowed in, and their id is learned
        await tgui.auth_gate(upd(log, text="/start", uid=501, username="BestloveB"), ctx)
        await tgui.auth_gate(upd(log, text="/start", uid=502, username="Cephasoben123"), ctx)
        assert sorted(app.disp.share_ids) == [501, 502]
        await settle()
        assert sum("now has full access" in x["text"] for x in bot.sent) == 5   # joins announced to the team
        bot.sent.clear()
        # owner's watchlist alert goes to owner + both shared users
        await cmd(app, ctx, log, "bscwatch")
        await say(ctx, log, "Shared Token")
        await say(ctx, log, "SHR")
        await app.disp.on_deployment(d("bsc", "0x" + "51" * 20, "Shared Token", "SHR"))
        await settle()
        assert sorted(s["chat_id"] for s in bot.sent) == [42, 501, 502]
        # a shared user adds to the same team list; everyone gets the alert
        await cmd(app, ctx, log, "corewatch", uid=501)
        await say(ctx, log, "Bests Coin", uid=501)
        await say(ctx, log, "BEST", uid=501)
        assert sorted(w["symbol"] for w in await app.db.list_watch()) == ["BEST", "SHR"]
        await app.disp.on_deployment(d("core", "0x" + "52" * 20, "Bests Coin", "BEST"))
        await settle()
        assert sorted(s["chat_id"] for s in bot.sent[3:]) == [42, 501, 502]
        # unshare: no longer receives alerts and is blocked
        await cmd(app, ctx, log, "unshare", args=["@BestloveB"])
        assert app.disp.share_ids == [502]
        with pytest.raises(ApplicationHandlerStop):
            await tgui.auth_gate(upd(log, text="hi", uid=501, username="BestloveB"), ctx)
    finally:
        await shutdown(app)


async def test_three_new_members_get_identical_access(tmp_path):
    """/share for three more people: each, on their own account, gets every alert and notification,
    uses every feature, can manage the team, and keeps access after a username change or restart."""
    path = str(tmp_path / "team3.db")
    app, bot = await boot(path)
    app.cfg.admin_ids = [42]
    ctx, log = ctx_for(app), []
    new = {601: "Jonathan_Chubi", 602: "Emmanuelvictor", 603: "Freshoil25"}
    try:
        await tgui.auth_gate(upd(log, text="/start", uid=42, username="owner"), ctx)
        await cmd(app, ctx, log, "share", args=["@" + n for n in new.values()])
        assert all(f"@{n.lower()}: ⏳" in log[-1][1] for n in new.values()), log[-1][1]
        for uid, name in new.items():
            await tgui.auth_gate(upd(log, text="/start", uid=uid, username=name), ctx)
        assert sorted(app.disp.share_ids) == [601, 602, 603]
        assert sorted(app.disp.team_chats) == [42, 601, 602, 603]
        assert sorted(app.disp.recipients) == [42, 601, 602, 603]       # system notifications too
        await cmd(app, ctx, log, "share", uid=603, args=[])             # a member sees the team status
        assert all(f"@{n.lower()}: ✅ connected" in log[-1][1] for n in new.values())
        await settle()
        bot.sent.clear()

        # a new member adds a token (any chain); every member gets each deployment alert once
        await cmd(app, ctx, log, "basewatch", uid=602)
        await say(ctx, log, "Fresh Oil", uid=602)
        await say(ctx, log, "FOIL", uid=602)
        assert "watching Base" in log[-1][1], log[-3:]
        for i, chain in enumerate(["base", "base", "base"]):
            await app.disp.on_deployment(d(chain, "0x" + f"{0x61 + i:02x}" * 20, "Fresh Oil", "FOIL"))
        t0 = time.time()      # sender is rate-limited per chat (burst 5, then 1/s)
        while len(bot.sent) < 12 and time.time() - t0 < 10:
            await settle()
        for i in range(3):
            addr = "0x" + f"{0x61 + i:02x}" * 20
            assert sorted(x["chat_id"] for x in bot.sent if addr in x["text"]) == [42, 601, 602, 603]
        # system notifications (e.g. the bot started message) reach everyone
        await app.disp.notify("✅ <b>Deployment alert bot started</b>")
        t0 = time.time()      # sender is rate-limited per chat (burst 5, then 1/s)
        while sum("bot started" in x["text"] for x in bot.sent) < 4 and time.time() - t0 < 10:
            await settle()
        assert sorted(x["chat_id"] for x in bot.sent if "bot started" in x["text"]) == [42, 601, 602, 603]
        # another member removes the entry: shared list for everyone
        w = (await app.db.list_watch())[0]
        await tgui.on_callback(upd(log, data=f"w:dd:{w['id']}", uid=601, username="Jonathan_Chubi"), ctx)
        assert await app.db.list_watch() == []

        # a member changes their Telegram username: still has access (tied to the user id)
        await tgui.auth_gate(upd(log, text="/menu", uid=603, username="FreshOilNew"), ctx)
        assert 603 in app.disp.share_ids
    finally:
        await shutdown(app)

    # restart: everyone keeps access and alerts
    app, bot = await boot(path)
    app.cfg.admin_ids = [42]
    await app.disp.reload_shares()
    try:
        assert sorted(app.disp.team_chats) == [42, 601, 602, 603]
    finally:
        await shutdown(app)
