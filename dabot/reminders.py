"""Launchpad reminders: 24h before, 1h before, and at the expected launch time."""
from __future__ import annotations

import asyncio
import logging
import time

from telegram import InlineKeyboardButton, InlineKeyboardMarkup

from .dispatcher import Dispatcher
from .fmt import chain_label, esc, fmt_time

log = logging.getLogger(__name__)


async def check_launchpads(disp: Dispatcher) -> None:
    now = time.time()
    tz = disp.s("timezone", "UTC")
    for lp in await disp.db.list_launchpads(status="Upcoming"):
        at = lp.get("launch_at")
        if not at:
            continue
        dt = at - now
        ccfg = disp.cfg.chains.get(lp["chain"])
        head = f"<b>{esc(lp['name'])}</b> · {esc(chain_label(ccfg, lp['chain']))}"
        links = []
        if lp.get("website"):
            links.append(InlineKeyboardButton("🌐 Website", url=lp["website"]))
        if lp.get("twitter"):
            links.append(InlineKeyboardButton("𝕏 Twitter", url=lp["twitter"]))
        open_btn = [InlineKeyboardButton("🎯 Open", callback_data=f"lp:v:{lp['id']}")]
        if disp.on("reminder_24h") and not lp["reminded_24h"] and 3600 < dt <= 86400:
            await disp.db.update_launchpad(lp["id"], "reminded_24h", 1)
            await disp.notify(f"⏰ <b>Launch in {dt / 3600:.0f}h</b>\n\n{head}\nExpected: {fmt_time(at, tz, False)}",
                              InlineKeyboardMarkup([links, open_btn] if links else [open_btn]), priority=True)
        elif disp.on("reminder_1h") and not lp["reminded_1h"] and 0 < dt <= 3600:
            await disp.db.update_launchpad(lp["id"], "reminded_24h", 1)
            await disp.db.update_launchpad(lp["id"], "reminded_1h", 1)
            await disp.notify(f"⏰ <b>Launch in {max(1, dt / 60):.0f} min</b>\n\n{head}\nExpected: {fmt_time(at, tz, False)}",
                              InlineKeyboardMarkup([links, open_btn] if links else [open_btn]), priority=True)
        elif not lp["reminded_start"] and -86400 < dt <= 0:
            for f in ("reminded_24h", "reminded_1h", "reminded_start"):
                await disp.db.update_launchpad(lp["id"], f, 1)
            kb = [[InlineKeyboardButton("🟢 Mark as Live", callback_data=f"lp:s:{lp['id']}:Live"),
                   InlineKeyboardButton("🗓 Still upcoming", callback_data=f"lp:v:{lp['id']}")]]
            if links:
                kb.insert(0, links)
            await disp.notify(f"🚀 <b>Expected launch time reached</b>\n\n{head}\nExpected: {fmt_time(at, tz, False)}\n\n"
                              "Is it live? Mark it so the status stays accurate.", InlineKeyboardMarkup(kb), priority=True)


async def reminder_loop(disp: Dispatcher, interval: float = 30.0) -> None:
    while True:
        try:
            await check_launchpads(disp)
        except Exception:  # noqa: BLE001
            log.exception("launchpad reminder check failed")
        await asyncio.sleep(interval)
