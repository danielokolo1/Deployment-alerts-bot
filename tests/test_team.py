"""Shared team watchlist: the owner + two friends (added with /share) see one list and all get every alert."""
import asyncio
import time
from types import SimpleNamespace

import pytest
from telegram.ext import ApplicationHandlerStop

from dabot import tgui
from dabot.models import Deployment, Stage
from tests.test_ui import upd
from tests.test_workflow import boot, ctx_for, shutdown

OWNER, F1, F2, STRANGER = 42, 501, 502, 999
NAMES = {OWNER: "danielk", F1: "BestloveB", F2: "CEPHASOBEN123"}


def d(chain, addr, name, symbol):
    return Deployment(chain=chain, address=addr, tx_hash="tx" + addr[-6:], deployer="0x" + "de" * 20, stage=Stage.INCLUDED,
                      block_number=1, timestamp=int(time.time()), name=name, symbol=symbol, is_token=True, source="direct")


class Team:
    def __init__(self, app):
        self.app = app
        self.ctx = {u: ctx_for(app) for u in NAMES}   # separate Telegram sessions (user_data) per person
        for c in self.ctx.values():
            c.application = self.ctx[OWNER].application   # one bot, shared bot_data
        self.log = []

    async def gate(self, uid):
        await tgui.auth_gate(upd(self.log, text="/start", uid=uid, username=NAMES.get(uid, "stranger")), self.ctx[OWNER])

    async def command(self, uid, handler, args=None):
        u = upd(self.log, uid=uid, username=NAMES[uid])
        c = self.ctx[uid] if args is None else SimpleNamespace(**vars(self.ctx[uid]), args=args)
        await handler(u, c)
        return self.log[-1][1]

    async def text(self, uid, text):
        await tgui.on_text(upd(self.log, text=text, uid=uid, username=NAMES[uid]), self.ctx[uid])
        return self.log[-1][1]

    async def press(self, uid, data):
        u = upd(self.log, data=data, uid=uid, username=NAMES[uid])
        await tgui.on_callback(u, self.ctx[uid])
        return self.log[-1][1], u.callback_query.answers

    async def add(self, uid, cmd, name, ticker):
        await self.command(uid, tgui.cmd_chainwatch(tgui.WATCH_COMMANDS[cmd]))
        await self.text(uid, name)
        return await self.text(uid, ticker)

    async def watchlist(self, uid):
        return await self.command(uid, tgui.cmd_screen("watch"))


async def wait_sent(bot, n, timeout=8):
    t0 = time.time()
    while len(bot.sent) < n and time.time() - t0 < timeout:
        await asyncio.sleep(0.05)
    await asyncio.sleep(0.2)


async def setup_team(app):
    t = Team(app)
    for uid in NAMES:
        await t.gate(uid)            # owner opens the bot
        if uid == OWNER:
            await t.command(OWNER, tgui.cmd_share, args=["@BestloveB", "@CEPHASOBEN123"])
    for uid in (F1, F2):
        await t.gate(uid)            # friends tap Start once
    assert sorted(app.disp.team_chats) == [OWNER, F1, F2]
    # each new member's first visit is announced to the team so far (2 + 3 messages)
    bot = app.disp.bot
    await wait_sent(bot, 5)
    assert sum("now has full access" in s["text"] for s in bot.sent) == 5
    bot.sent.clear()
    return t


async def test_shared_team_watchlist_scenarios(tmp_path):
    path = str(tmp_path / "team.db")
    app, bot = await boot(path)
    try:
        t = await setup_team(app)
        # unauthorised users can't view or change anything
        with pytest.raises(ApplicationHandlerStop):
            await t.gate(STRANGER)

        # 1) I add a token and both friends can see it
        assert "team watchlist" in await t.add(OWNER, "bscwatch", "Baby Peppin", "PEPPIN")
        for uid in (F1, F2):
            wl = await t.watchlist(uid)
            assert "Baby Peppin" in wl and "$PEPPIN" in wl and "BSC / BEP20" in wl and "by @danielk" in wl

        # 2) Friend 1 adds a token and I can see it
        await t.add(F1, "corewatch", "Core Kitty", "KITTY")
        wl = await t.watchlist(OWNER)
        assert "Core Kitty" in wl and "by @bestloveb" in wl and "Baby Peppin" in wl and "by you" in wl

        # 3) Friend 2 adds a token and everyone can see it
        await t.add(F2, "solwatch", "Sol Frog", "SFROG")
        lists = [await t.watchlist(uid) for uid in NAMES]
        for wl in lists:
            for tok in ("Baby Peppin", "Core Kitty", "Sol Frog"):
                assert tok in wl
            assert "🟢 Monitoring" in wl or "Paused" in wl   # monitoring status shown (chains are off in tests)
            assert "added 20" in wl
        # the same token can't be added twice by different people (one entry, monitored once)
        assert "already on the team watchlist" in await t.add(F2, "bscwatch", "baby peppin", "$peppin")
        assert len(await app.db.list_watch()) == 3

        # 4) a watched token is deployed: all three get the alert, once each (any matching entry)
        await app.disp.on_deployment(d("bsc", "0x" + "a1" * 20, "Baby Peppin", "ABC"))       # name match
        await app.disp.on_deployment(d("core", "0x" + "a2" * 20, "Whatever", "KITTY"))       # ticker match
        await app.disp.on_deployment(d("solana", "MintSolFrog1", "Sol Frog", "SFROG"))       # both
        await app.disp.on_deployment(d("bsc", "0x" + "a3" * 20, "Unrelated", "NOPE"))        # neither
        await wait_sent(bot, 9)
        assert len(bot.sent) == 9
        for addr in ("0x" + "a1" * 20, "0x" + "a2" * 20, "MintSolFrog1"):
            assert sorted(s["chat_id"] for s in bot.sent if addr in s["text"]) == [OWNER, F1, F2]
        assert not any("0x" + "a3" * 20 in s["text"] for s in bot.sent)

        # 5) Friend 2 removes a token: gone for everyone, no more alerts for it
        kitty = next(w for w in await app.db.list_watch() if w["symbol"] == "KITTY")
        await t.press(F2, f"w:d:{kitty['id']}")
        await t.press(F2, f"w:dd:{kitty['id']}")
        for uid in NAMES:
            assert "Core Kitty" not in await t.watchlist(uid)
        await app.disp.on_deployment(d("core", "0x" + "a4" * 20, "Core Kitty", "KITTY"))
        await asyncio.sleep(0.4)
        assert len(bot.sent) == 9

        # 7) all three use the bot at the same moment: no lost or mixed-up entries
        await asyncio.gather(
            t.add(OWNER, "ethwatch", "Eth Dog", "EDOG"),
            t.add(F1, "rhwatch", "Robin Bird", "RBIRD"),
            t.add(F2, "corewatch", "Core Bear", "CBEAR"),
        )
        syms = sorted(w["symbol"] for w in await app.db.list_watch())
        assert syms == ["CBEAR", "EDOG", "PEPPIN", "RBIRD", "SFROG"]
        added = {w["symbol"]: w["user_id"] for w in await app.db.list_watch()}
        assert (added["EDOG"], added["RBIRD"], added["CBEAR"]) == (OWNER, F1, F2)
    finally:
        await shutdown(app)

    # 6) restart: the shared list and the team are restored; alerts still reach all three, no repeats
    app, bot = await boot(path)
    try:
        assert sorted(w["symbol"] for w in await app.db.list_watch()) == ["CBEAR", "EDOG", "PEPPIN", "RBIRD", "SFROG"]
        assert sorted(app.disp.team_chats) == [OWNER, F1, F2]
        await app.disp.on_deployment(d("bsc", "0x" + "a1" * 20, "Baby Peppin", "ABC"))   # already alerted before restart
        await app.disp.on_deployment(d("ethereum", "0x" + "a5" * 20, "Eth Dog", "EDOG"))
        await wait_sent(bot, 3)
        assert sorted(s["chat_id"] for s in bot.sent) == [OWNER, F1, F2]
        assert all("Eth Dog" in s["text"] for s in bot.sent)
    finally:
        await shutdown(app)
