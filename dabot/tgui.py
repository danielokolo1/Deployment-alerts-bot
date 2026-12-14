"""Telegram dashboard: menus, inline buttons, add/edit flows. Admin-only."""
from __future__ import annotations

import logging
import re
import time
from datetime import datetime
from typing import Any, Optional

from solders.pubkey import Pubkey
from telegram import BotCommand, InlineKeyboardButton as B, InlineKeyboardMarkup as KB, Update
from telegram.constants import ParseMode
from telegram.error import BadRequest
from telegram.ext import (Application, ApplicationHandlerStop, CallbackQueryHandler, CommandHandler, ContextTypes,
                          MessageHandler, TypeHandler, filters)

from .app import App
from .db import norm_address
from .dispatcher import deployment_markup, norm_name, norm_symbol
from .fmt import CHAIN_EMOJI, ago, chain_label, esc, fmt_time, format_deployment, short, tzinfo
from .models import STATE_EMOJI, ChainState, Stage

log = logging.getLogger(__name__)

STATUS_EMOJI = {"Upcoming": "🗓", "Live": "🟢", "Completed": "✅"}
STAGE_EMOJI = {Stage.PENDING: "⏳", Stage.INCLUDED: "📦", Stage.CONFIRMED: "✅", Stage.DROPPED: "⚠️"}
HOME = B("🏠 Main menu", callback_data="m:main")
# per-chain watch commands: /corewatch, /bscwatch, /ethwatch, /solwatch (+ /rhwatch, /basewatch)
WATCH_COMMANDS = {"corewatch": "core", "bscwatch": "bsc", "ethwatch": "ethereum", "solwatch": "solana", "rhwatch": "robinhood", "basewatch": "base"}
CHAIN_ORDER = ["core", "bsc", "ethereum", "solana", "robinhood", "base"]
CHAIN_GROUP = {"core": "Core Chain", "bsc": "BSC / BEP20", "ethereum": "Ethereum", "solana": "Solana",
               "robinhood": "Robinhood Chain", "base": "Base", "any": "Any chain"}

WATCH_FIELDS = {"name": "Token name", "symbol": "Ticker", "chain": "Blockchain", "address": "Contract / mint address",
                "deployer": "Deployer wallet"}
LP_FIELDS = {"name": "Launchpad name", "chain": "Blockchain", "website": "Official website", "twitter": "X (Twitter) link",
             "launch_at": "Expected launch date", "status": "Launch status", "notes": "Notes",
             "watch_address": "Auto-detect address"}
WATCH_STEPS = ["name", "symbol"]
LP_STEPS = ["name", "chain", "website", "twitter", "launch_at", "status", "notes", "watch_address"]
OPTIONAL = {"address", "deployer", "website", "twitter", "launch_at", "notes", "watch_address"}

PROMPTS = {
    "name": "Send the <b>{label}</b>.",
    "symbol": "Send the <b>ticker</b> (symbol), for example <code>PEPE</code>.",
    "chain": "Choose the <b>blockchain</b> to watch, or <b>Any chain</b>:",
    "address": "Send the token's <b>contract address</b> (EVM <code>0x…</code> or Solana mint). "
               "The bot then also alerts you about its on-chain activity.",
    "deployer": "Send the <b>deployer wallet</b> address. From then on, only deployments from this wallet "
                "match, so copycat tokens with the same name and ticker are ignored.",
    "website": "Send the <b>official website</b> URL.",
    "twitter": "Send the <b>X (Twitter)</b> link or @handle.",
    "launch_at": "Send the <b>expected launch date</b>, in your time zone ({tz}):\n"
                 "<code>2026-12-24</code> or <code>2026-12-24 18:00</code>",
    "status": "Choose the <b>launch status</b>:",
    "notes": "Send any <b>additional notes</b>.",
    "watch_address": "Optional: send the launchpad's <b>deployer or factory address</b>. When it deploys a token, "
                     "the bot automatically switches this launchpad to <b>Live</b> and alerts you.",
}


def app_of(ctx: ContextTypes.DEFAULT_TYPE) -> App:
    return ctx.application.bot_data["app"]


# ============================================================== auth
def is_allowed(app: App, user) -> bool:
    if user is None:
        return False
    if user.id in app.cfg.admin_ids or user.id in app.disp.share_ids:
        return True
    return bool(user.username) and user.username.lower() in app.disp.share_usernames


async def auth_gate(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    app = app_of(ctx)
    user = update.effective_user
    if user is not None and is_allowed(app, user):
        known = ctx.application.bot_data.setdefault("known_users", {})
        if known.get(user.id) != user.username:   # learn username -> id (needed to message shared users)
            known[user.id] = user.username
            await app.db.remember_user(user.id, user.username)
            if user.id not in app.cfg.admin_ids and user.id not in app.disp.share_ids:
                await app.disp.reload_shares()
                if user.id in app.disp.share_ids:
                    name = f"@{user.username}" if user.username else str(user.id)
                    await app.disp.notify(f"✅ <b>{esc(name)}</b> opened the bot and now has full access: same watchlist, "
                                          "same alerts and notifications, same commands.", priority=True)
        return
    if update.callback_query:
        await update.callback_query.answer("Not authorised.", show_alert=True)
    elif update.effective_message and update.effective_chat and update.effective_chat.type == "private":
        await update.effective_message.reply_text(
            f"⛔ This bot is private. Your Telegram id is {user.id if user else '?'}.")
    log.warning("blocked unauthorised user %s", user.id if user else None)
    raise ApplicationHandlerStop


# ============================================================== helpers
async def show(update: Update, text: str, kb: Optional[KB] = None) -> None:
    q = update.callback_query
    if q is not None:
        try:
            await q.edit_message_text(text, parse_mode=ParseMode.HTML, reply_markup=kb, disable_web_page_preview=True)
            return
        except BadRequest as e:
            if "not modified" in str(e).lower():
                return
            # message too old / not text: fall through and send a new one
    await update.effective_chat.send_message(text, parse_mode=ParseMode.HTML, reply_markup=kb,
                                             disable_web_page_preview=True)


def onoff(v: bool) -> str:
    return "ON ✅" if v else "OFF ❌"


def chain_picker(app: App, prefix: str = "f:ch") -> list[list[B]]:
    keys = list(app.cfg.chains)
    btns = [B(f"{CHAIN_EMOJI.get(k, '⛓️')} {app.cfg.chains[k].short}", callback_data=f"{prefix}:{k}") for k in keys]
    return [btns[i:i + 3] for i in range(0, len(btns), 3)]


def valid_address(app: App, chain: str, text: str) -> Optional[str]:
    c = app.chain(chain)
    t = text.strip()
    if c and c.type == "solana":
        try:
            Pubkey.from_string(t)
            return t
        except Exception:  # noqa: BLE001
            return None
    return t.lower() if re.fullmatch(r"0x[0-9a-fA-F]{40}", t) else None


def valid_wallet(app: App, chain: Optional[str], text: str) -> Optional[str]:
    if chain and chain != "any":
        return valid_address(app, chain, text)
    t = text.strip()
    if re.fullmatch(r"0x[0-9a-fA-F]{40}", t):
        return t.lower()
    try:
        Pubkey.from_string(t)
        return t
    except Exception:  # noqa: BLE001
        return None


def parse_date(text: str, tz: str) -> Optional[int]:
    t = text.strip()
    for f in ("%Y-%m-%d %H:%M", "%Y-%m-%d", "%d.%m.%Y %H:%M", "%d.%m.%Y", "%d/%m/%Y %H:%M", "%d/%m/%Y"):
        try:
            dt = datetime.strptime(t, f).replace(tzinfo=tzinfo(tz))
            return int(dt.timestamp())
        except ValueError:
            continue
    return None


def norm_url(text: str) -> str:
    t = text.strip()
    if t.startswith("@"):
        return f"https://x.com/{t[1:]}"
    if not re.match(r"https?://", t):
        t = "https://" + t
    return t


# ============================================================== screens
async def screen_main(app: App, uid: Optional[int] = None) -> tuple[str, KB]:
    online = sum(1 for m in app.monitors.values() if m.status.state == ChainState.ONLINE)
    mine = len(await app.db.list_watch())
    text = ("🤖 <b>Token Deployment Watcher</b>\n\n"
            "Your team shares one watchlist. The bot watches every new deployment and alerts the whole team "
            "<b>only</b> when a token on that list is deployed.\n\n"
            f"⛓️ Chains online: <b>{online}/{len(app.monitors)}</b>\n"
            f"👀 Tokens on the team watchlist: <b>{mine}</b>\n"
            f"🔔 Alerts: <b>{'ON' if app.disp.on('alerts_enabled') else 'OFF'}</b>\n\nChoose a section:")
    kb = KB([
        [B("➕ Add Token to Watchlist", callback_data="w:add")],
        [B("📋 My Watchlist", callback_data="m:watch")],
        [B("🎯 Upcoming Launchpads", callback_data="m:lp"), B("⛓️ Supported Blockchains", callback_data="m:chains")],
        [B("⚙️ Settings", callback_data="m:settings"), B("📊 Monitoring Status", callback_data="m:status")],
    ])
    return text, kb


async def screen_recent(app: App, chain: str) -> tuple[str, KB]:
    deps = await app.db.recent_deployments(limit=10, chain=None if chain == "all" else chain,
                                           tokens_only=app.disp.on("tokens_only"))
    title = "all chains" if chain == "all" else app.cfg.chains[chain].name
    lines = [f"📜 <b>Recent deployments</b> ({esc(title)})\n"]
    rows = []
    if not deps:
        lines.append("<i>Nothing detected yet.</i>")
    for dep in deps:
        c = app.chain(dep.chain)
        sym = f"${dep.symbol}" if dep.symbol else (dep.name or short(dep.address))
        lines.append(f"{STAGE_EMOJI[dep.stage]} {CHAIN_EMOJI.get(dep.chain, '')} <b>{esc(sym)}</b> "
                     f"<code>{esc(dep.address)}</code> · {ago(dep.detected_at)}")
        rows.append([B(f"{STAGE_EMOJI[dep.stage]} {c.short if c else dep.chain} · {sym[:24]}", callback_data=f"d:v:{dep.id}")])
    filt = [B("All", callback_data="d:r:all")] + [B(c.short, callback_data=f"d:r:{k}") for k, c in app.cfg.chains.items()]
    rows.append(filt[:3])
    rows.append(filt[3:])
    rows.append([B("⬅️ Back", callback_data="m:status"), HOME])
    return "\n".join(lines), KB(rows)


def watch_status(app: App, w: dict, stats: dict) -> str:
    if not app.disp.on("alerts_enabled"):
        st = "⏸ Paused (alerts are off in Settings)"
    elif w.get("chain") not in (None, "", "any") and not app.chain_enabled(w["chain"]):
        st = "⏸ Paused (chain monitor is off)"
    else:
        st = "🟢 Monitoring"
    n, last = stats.get(w["id"], (0, None))
    if n:
        st += f" · {n} found, last {ago(last)}"
    return st


def added_by(app: App, user_id: Optional[int], viewer: Optional[int], names: dict[int, str]) -> str:
    if not user_id:
        return "owner"
    if user_id == viewer:
        return "you"
    return f"@{names[user_id]}" if names.get(user_id) else f"user {user_id}"


def watch_scope(app: App, w: dict) -> str:
    ch = w.get("chain")
    return "any chain" if ch in (None, "", "any") else chain_label(app.chain(ch), ch)


async def screen_watch(app: App, uid: Optional[int] = None) -> tuple[str, KB]:
    items = await app.db.list_watch()
    stats = await app.db.watch_hit_stats()
    names = await app.db.usernames()
    tz = app.disp.s("timezone", "UTC")
    team = ", ".join(added_by(app, u, uid, names) for u in app.disp.team_chats)
    lines = ["📋 <b>Shared Team Watchlist</b>", f"<i>Everyone on the team sees this list and gets every alert: {esc(team)}</i>"]
    rows = []
    if not items:
        lines.append("\n<i>You're not watching any tokens yet. Use /corewatch, /bscwatch, /ethwatch or /solwatch, "
                     "or tap ➕ below.</i>")
    groups: dict[str, list[dict]] = {}
    for w in items:
        groups.setdefault(w.get("chain") or "any", []).append(w)
    order = [k for k in CHAIN_ORDER if k in groups] + [k for k in groups if k not in CHAIN_ORDER]
    for k in order:
        lines.append(f"\n{CHAIN_EMOJI.get(k, '🌐')} <b>{esc(CHAIN_GROUP.get(k, k))}</b>")
        for w in groups[k]:
            lines.append(f"• <b>{esc(w['name'])}</b> (${esc(w['symbol'])})\n"
                         f"   {esc(watch_status(app, w, stats))}\n"
                         f"   Network: {esc(watch_scope(app, w))} · added {fmt_time(w['created_at'], tz, False)}"
                         f" by {esc(added_by(app, w.get('user_id'), uid, names))}"
                         + (" · 👤 deployer locked" if w.get("deployer") else "")
                         + (" · 📍 address set" if w.get("address") else ""))
            rows.append([B(f"{CHAIN_EMOJI.get(k, '🌐')} ${w['symbol']} · {w['name']}"[:40], callback_data=f"w:v:{w['id']}"),
                         B("🗑 Remove", callback_data=f"w:d:{w['id']}")])
    rows.append([B("➕ Add Token to Watchlist", callback_data="w:add")])
    rows.append([HOME])
    return "\n".join(lines), KB(rows)


async def screen_watch_add(app: App) -> tuple[str, KB]:
    btns = [B(f"{CHAIN_EMOJI.get(k, '')} {CHAIN_GROUP[k]}", callback_data=f"w:addc:{k}") for k in CHAIN_ORDER if k in app.cfg.chains]
    rows = [btns[i:i + 2] for i in range(0, len(btns), 2)]
    rows.append([B("🌐 Any chain", callback_data="w:addc:any")])
    rows.append([B("✖️ Cancel", callback_data="m:watch")])
    return ("➕ <b>Add Token to Watchlist</b>\n\nWhich blockchain should the bot watch for this token?\n"
            "<i>Shortcuts: /corewatch · /bscwatch · /ethwatch · /solwatch</i>"), KB(rows)


async def screen_watch_item(app: App, wid: int, uid: Optional[int] = None) -> tuple[str, KB]:
    w = await app.db.get_watch(wid)
    if not w:
        return "That token is no longer on the watchlist.", KB([[B("⬅️ Back", callback_data="m:watch")]])
    stats = await app.db.watch_hit_stats()
    c = app.chain(w["chain"]) if w.get("chain") not in (None, "", "any") else None
    text = (f"👀 <b>{esc(w['name'])}</b> (${esc(w['symbol'])})\n\n"
            f"<b>Monitoring status:</b> {esc(watch_status(app, w, stats))}\n"
            f"<b>Date added:</b> {fmt_time(w['created_at'], app.disp.s('timezone', 'UTC'), False)}\n"
            f"<b>Added by:</b> {esc(added_by(app, w.get('user_id'), uid, await app.db.usernames()))}\n"
            f"<b>Watching on:</b> {esc(watch_scope(app, w))}\n"
            f"<b>Deployer wallet:</b> {('<code>' + esc(w['deployer']) + '</code>') if w.get('deployer') else '<i>any (not locked)</i>'}\n"
            f"<b>Contract:</b> {('<code>' + esc(w['address']) + '</code>') if w.get('address') else '<i>not deployed / not set</i>'}\n\n"
            "<i>A deployment matches when its name OR its ticker matches (alerted once). "
            "Lock a chain or deployer wallet to make matching stricter.</i>")
    rows = [[B("✏️ Name", callback_data=f"w:e:{wid}:name"), B("✏️ Ticker", callback_data=f"w:e:{wid}:symbol")],
            [B("⛓️ Chain", callback_data=f"w:e:{wid}:chain"), B("👤 Deployer", callback_data=f"w:e:{wid}:deployer")],
            [B("📍 Contract address", callback_data=f"w:e:{wid}:address")]]
    if w.get("address") and c:
        rows.append([B("🔍 Explorer", url=c.explorer_address(w["address"]))])
    rows.append([B("🗑 Remove", callback_data=f"w:d:{wid}"), B("⬅️ Back", callback_data="m:watch")])
    return text, KB(rows)


def lp_when(lp: dict, tz: str) -> str:
    if not lp.get("launch_at"):
        return "date not set"
    dt = lp["launch_at"] - time.time()
    rel = f"in {dt / 86400:.1f}d" if dt > 86400 else (f"in {dt / 3600:.1f}h" if dt > 0 else "date passed")
    return f"{fmt_time(lp['launch_at'], tz, False)} ({rel})"


async def screen_lp(app: App) -> tuple[str, KB]:
    items = await app.db.list_launchpads()
    tz = app.disp.s("timezone", "UTC")
    lines = ["🎯 <b>Upcoming Launchpads</b>\n"]
    if not items:
        lines.append("<i>No launchpads yet. Tap ➕ to add one.</i>")
    rows = []
    for lp in items:
        lines.append(f"{STATUS_EMOJI.get(lp['status'], '')} {CHAIN_EMOJI.get(lp['chain'], '')} <b>{esc(lp['name'])}</b> · "
                     f"{esc(lp['status'])} · {esc(lp_when(lp, tz))}")
        rows.append([B(f"{STATUS_EMOJI.get(lp['status'], '')} {lp['name']}"[:60], callback_data=f"lp:v:{lp['id']}")])
    rows.append([B("➕ Add launchpad", callback_data="lp:add")])
    rows.append([HOME])
    return "\n".join(lines), KB(rows)


async def screen_lp_item(app: App, lid: int) -> tuple[str, KB]:
    lp = await app.db.get_launchpad(lid)
    if not lp:
        return "That launchpad no longer exists.", KB([[B("⬅️ Back", callback_data="m:lp")]])
    c = app.chain(lp["chain"])
    tz = app.disp.s("timezone", "UTC")
    text = (f"🎯 <b>{esc(lp['name'])}</b>\n\n"
            f"<b>Status:</b> {STATUS_EMOJI.get(lp['status'], '')} {esc(lp['status'])}\n"
            f"<b>Blockchain:</b> {esc(chain_label(c, lp['chain']))}\n"
            f"<b>Expected launch:</b> {esc(lp_when(lp, tz))}\n"
            f"<b>Website:</b> {esc(lp.get('website') or '-')}\n"
            f"<b>X (Twitter):</b> {esc(lp.get('twitter') or '-')}\n"
            f"<b>Auto-detect address:</b> {('<code>' + esc(lp['watch_address']) + '</code>') if lp.get('watch_address') else '-'}\n"
            f"<b>Notes:</b> {esc(lp.get('notes') or '-')}")
    rows = [[B(f"{'• ' if lp['status'] == s else ''}{STATUS_EMOJI[s]} {s}", callback_data=f"lp:s:{lid}:{s}")
             for s in ("Upcoming", "Live", "Completed")]]
    links = []
    if lp.get("website"):
        links.append(B("🌐 Website", url=lp["website"]))
    if lp.get("twitter"):
        links.append(B("𝕏 Twitter", url=lp["twitter"]))
    if links:
        rows.append(links)
    rows += [[B("✏️ Name", callback_data=f"lp:e:{lid}:name"), B("✏️ Chain", callback_data=f"lp:e:{lid}:chain"),
              B("✏️ Date", callback_data=f"lp:e:{lid}:launch_at")],
             [B("✏️ Website", callback_data=f"lp:e:{lid}:website"), B("✏️ X link", callback_data=f"lp:e:{lid}:twitter"),
              B("✏️ Notes", callback_data=f"lp:e:{lid}:notes")],
             [B("✏️ Auto-detect address", callback_data=f"lp:e:{lid}:watch_address")],
             [B("🗑 Delete", callback_data=f"lp:d:{lid}"), B("⬅️ Back", callback_data="m:lp")]]
    return text, KB(rows)


async def screen_chains(app: App) -> tuple[str, KB]:
    lines = ["⛓️ <b>Supported Blockchains</b>\n"]
    rows = []
    for k, c in app.cfg.chains.items():
        m = app.monitors.get(k)
        st = m.status if m else None
        state = st.state if st else ChainState.OFFLINE
        conf = c.confirm.replace("depth:", "").replace("tag:", "").replace("commitment:", "")
        conf = f"{conf} blocks deep" if conf.isdigit() else conf
        pend = "n/a (no public mempool)" if (c.type == "solana" or not c.pending) else (
            "supported" if st and st.pending_supported else ("not on this endpoint" if st and st.pending_supported is False else "checking"))
        mode = {"lean": "tokens (lean)", "full": "all contracts (full)", "launchpads": "pump.fun launches",
                "all_mints": "all mints"}.get(c.mode or ("launchpads" if c.type == "solana" else "lean"), c.mode)
        lines.append(f"{STATE_EMOJI[state]} <b>{esc(c.name)}</b>" + (f" · id {c.chain_id}" if c.chain_id else "") + f" · {esc(mode)}\n"
                     f"   {esc(state.value)} · {esc(st.mode if st else '-')} · {esc(st.endpoint if st and st.endpoint else '-')}\n"
                     f"   Block time ~{c.block_time:g}s · Confirmed = {esc(conf)} · Pending: {pend}")
        on = app.chain_enabled(k)
        rows.append([B(f"{CHAIN_EMOJI.get(k, '⛓️')} {c.short}: monitoring {'ON ✅' if on else 'OFF ❌'}", callback_data=f"c:t:{k}")])
    lines.append("\nTap a chain to switch its monitor on or off.")
    rows.append([B("🔄 Refresh", callback_data="m:chains"), HOME])
    return "\n".join(lines), KB(rows)


THROTTLES = ["30", "60", "300", "900"]


async def screen_settings(app: App) -> tuple[str, KB]:
    d = app.disp
    thr = d.s("watch_throttle_sec", "60")
    text = ("⚙️ <b>Settings</b>\n\n"
            f"🔔 Watchlist deployment alerts: <b>{onoff(d.on('alerts_enabled'))}</b>\n"
            "🚫 Alerts for random deployments: <b>OFF</b> (only your watchlist)\n"
            f"📍 Contract activity summary at most every <b>{int(thr) // 60 if int(thr) >= 60 else thr}"
            f"{'m' if int(thr) >= 60 else 's'}</b>\n"
            f"⏰ Launch reminders: 24h <b>{onoff(d.on('reminder_24h'))}</b> · 1h <b>{onoff(d.on('reminder_1h'))}</b>\n"
            f"🌍 Time zone: <b>{esc(d.s('timezone', 'UTC'))}</b>\n\n"
            f"Admins: {', '.join(str(a) for a in app.cfg.admin_ids)}\n"
            f"👥 Team with full access: {', '.join('@' + esc(u) for u in d.share_usernames) or 'nobody'}"
            f" ({len(d.share_ids)} connected)\n<i>Add with /share @username, remove with /unshare @username</i>")
    kb = KB([
        [B(f"🔔 Alerts {onoff(d.on('alerts_enabled'))}", callback_data="s:t:alerts_enabled:settings")],
        [B("📍 Activity summary interval", callback_data="s:thr")],
        [B(f"⏰ 24h {onoff(d.on('reminder_24h'))}", callback_data="s:t:reminder_24h:settings"),
         B(f"⏰ 1h {onoff(d.on('reminder_1h'))}", callback_data="s:t:reminder_1h:settings")],
        [B("🌍 Change time zone", callback_data="s:tz")],
        [HOME],
    ])
    return text, kb


async def screen_status(app: App) -> tuple[str, KB]:
    db = app.db
    total = await db.count_deployments()
    day = await db.count_deployments(since=time.time() - 86400)
    watch = len(await db.list_watch())
    upcoming = await db.count_launchpads("Upcoming")
    live = await db.count_launchpads("Live")
    lines = ["📊 <b>Monitoring Status</b>\n"]
    last_any = 0.0
    for k, m in app.monitors.items():
        st, c = m.status, m.cfg
        last_any = max(last_any, st.last_update or 0)
        lat = f"{st.avg_latency:.1f}s" if st.avg_latency is not None else "-"
        mon = "monitoring" if m.running else "not monitoring"
        n = await db.count_deployments(since=time.time() - 86400, chain=k)
        lines.append(f"{STATE_EMOJI[st.state]} <b>{esc(c.name)}</b>: {esc(st.state.value)} ({mon})\n"
                     f"   Block/slot {st.last_block or '-':,} · updated {ago(st.last_update)} · {esc(st.mode)}\n"
                     f"   24h: {n:,} deployments · avg detection {lat} after block · reconnects {st.reconnects}"
                     if isinstance(st.last_block, int) else
                     f"{STATE_EMOJI[st.state]} <b>{esc(c.name)}</b>: {esc(st.state.value)} ({mon})\n"
                     f"   updated {ago(st.last_update)} · {esc(st.mode)} · reconnects {st.reconnects}")
        if getattr(m, "pumpportal_url", ""):
            lines.append(f"   PumpPortal feed: {esc(m.pumpportal_state)}")
        if st.last_error and st.state != ChainState.ONLINE:
            lines.append(f"   ⚠️ {esc(st.last_error[:160])}")
    lines += ["",
              f"🔎 Deployments scanned: <b>{total:,}</b> total · <b>{day:,}</b> in 24h (not alerted unless on a watchlist)",
              f"👀 Watched tokens (all users): <b>{watch}</b>",
              f"🎯 Launchpads: <b>{upcoming}</b> upcoming · <b>{live}</b> live",
              f"🕒 Last successful update: <b>{ago(last_any)}</b>",
              f"📨 Telegram messages sent since start: {app.disp.sent_count:,}"]
    errs = await db.recent_errors(5)
    if errs:
        lines.append("\n<b>Recent errors</b>")
        for e in errs:
            lines.append(f"• {ago(e['ts'])} [{esc(e['chain'] or '-')}] {esc(e['message'][:140])}")
    lines.append("\n🟢 Online · 🟠 Reconnecting · 🔴 Offline · ⚪ Disabled")
    return "\n".join(lines), KB([[B("📜 Recent detections", callback_data="d:r:all")],
                                 [B("🔄 Refresh", callback_data="m:status"), HOME]])


SCREENS = {"main": screen_main, "watch": screen_watch, "lp": screen_lp,
           "chains": screen_chains, "settings": screen_settings, "status": screen_status}


# ============================================================== flows
async def render(name: str, app: App, uid: Optional[int]) -> tuple[str, KB]:
    if name in ("main", "watch"):
        return await SCREENS[name](app, uid)
    return await SCREENS.get(name, screen_main)(app)


def flow_kb(field: str, optional: bool, app: App, kind: str = "") -> KB:
    rows = []
    if field == "chain":
        rows = chain_picker(app)
        if kind.startswith("watch"):
            rows.append([B("🌐 Any chain", callback_data="f:ch:any")])
    elif field == "status":
        rows = [[B(f"{STATUS_EMOJI[s]} {s}", callback_data=f"f:st:{s}") for s in ("Upcoming", "Live", "Completed")]]
    if optional:
        rows.append([B("⏭ Skip", callback_data="f:skip")])
    rows.append([B("✖️ Cancel", callback_data="f:cancel")])
    return KB(rows)


async def flow_prompt(update: Update, ctx, app: App) -> None:
    fl = ctx.user_data["flow"]
    field = fl["steps"][fl["i"]]
    labels = WATCH_FIELDS if fl["kind"].startswith("watch") else LP_FIELDS
    prompt = PROMPTS.get(field, "Send the <b>{label}</b>.").format(label=labels.get(field, field), tz=app.disp.s("timezone", "UTC"))
    title = {"watch_add": "➕ Add Token to Watchlist", "lp_add": "➕ Add launchpad"}.get(fl["kind"], "✏️ Edit")
    if fl["kind"] == "watch_add" and fl.get("chain") not in (None, "any"):
        title = f"➕ {CHAIN_EMOJI.get(fl['chain'], '')} {CHAIN_GROUP.get(fl['chain'], fl['chain'])} watch"
    progress = f" ({fl['i'] + 1}/{len(fl['steps'])})" if fl["kind"].endswith("_add") else ""
    optional = field in OPTIONAL
    if fl["kind"].endswith("_edit") and optional:
        prompt += "\nSend <code>-</code> to clear it."
    await show(update, f"<b>{title}{progress}</b>\n\n{prompt}", flow_kb(field, optional and fl["kind"].endswith("_add"), app, fl["kind"]))


async def flow_accept(update: Update, ctx, app: App, value: Any, from_button: bool = False) -> None:
    """Store a value for the current step; validate; advance or finish."""
    fl = ctx.user_data["flow"]
    field = fl["steps"][fl["i"]]
    chain = fl["data"].get("chain") or fl.get("chain")
    if isinstance(value, str) and not from_button:
        v = value.strip()
        if fl["kind"].endswith("_edit") and v == "-" and field in OPTIONAL:
            value = None
        elif field == "deployer":
            value = valid_wallet(app, chain, v)
            if value is None:
                await update.effective_chat.send_message("That doesn't look like a wallet address (0x… or Solana). Try again or /cancel.")
                return
        elif field == "address" and fl["kind"].startswith("watch"):
            value = valid_wallet(app, chain, v)
            if value is None:
                await update.effective_chat.send_message("That doesn't look like a contract address (0x… or Solana mint). Try again or /cancel.")
                return
        elif field in ("address", "watch_address"):
            value = valid_address(app, chain, v)
            if value is None:
                kind = "Solana mint (base58)" if app.chain(chain) and app.chain(chain).type == "solana" else "0x… EVM address"
                await update.effective_chat.send_message(f"That doesn't look like a valid {kind}. Try again or /cancel.")
                return
        elif field in ("website", "twitter"):
            value = norm_url(v)
        elif field == "launch_at":
            value = parse_date(v, app.disp.s("timezone", "UTC"))
            if value is None:
                await update.effective_chat.send_message("Couldn't read that date. Use 2026-12-24 or 2026-12-24 18:00.")
                return
        elif field == "symbol":
            value = v.lstrip("$").upper()[:20]
        elif field in ("chain", "status"):
            await update.effective_chat.send_message("Please choose with the buttons above.")
            return
        else:
            value = v[:200] if field != "notes" else v[:1000]
        if field in ("name",) and not value:
            return
    fl["data"][field] = value
    fl["i"] += 1
    if fl["i"] < len(fl["steps"]):
        await flow_prompt(update, ctx, app)
        return
    await flow_finish(update, ctx, app)


async def flow_finish(update: Update, ctx, app: App) -> None:
    fl = ctx.user_data.pop("flow")
    data = fl["data"]
    kind = fl["kind"]
    if kind == "watch_add":
        uid = update.effective_user.id
        chain = fl.get("chain") or "any"
        dup = next((w for w in await app.db.list_watch()
                    if norm_symbol(w["symbol"]) == norm_symbol(data["symbol"]) and norm_name(w["name"]) == norm_name(data["name"])
                    and (w.get("chain") or "any") == chain), None)
        if dup:
            await show_new(update, *(await screen_watch_item(app, dup["id"], update.effective_user.id)), prefix="ℹ️ This token is already on the team watchlist.\n\n")
            return
        wid = await app.db.add_watch(data["name"], data["symbol"], chain, None, user_id=uid)
        await app.disp.reload_watch()
        where = "every supported chain" if chain == "any" else CHAIN_GROUP.get(chain, chain)
        await show_new(update, *(await screen_watch_item(app, wid, update.effective_user.id)),
                       prefix=f"✅ Added to the team watchlist. Everyone on the team sees it and gets its alerts. "
                              f"The bot is now watching {esc(where)} for this token.\n\n")
        found = await app.disp.scan_recent(await app.db.get_watch(wid))
        if found:
            await update.effective_chat.send_message(f"🔎 Already deployed in the last 24 hours: {found} match(es), alert coming now.")
    elif kind == "watch_edit":
        wid = fl["id"]
        for f, v in data.items():
            await app.db.update_watch(wid, f, v)
        if "chain" in data:  # address formats depend on the chain
            w = await app.db.get_watch(wid)
            if w.get("address") and not valid_wallet(app, w["chain"], w["address"]):
                await app.db.update_watch(wid, "address", None)
            if w.get("deployer") and not valid_wallet(app, w["chain"], w["deployer"]):
                await app.db.update_watch(wid, "deployer", None)
        await app.disp.reload_watch()
        await show_new(update, *(await screen_watch_item(app, wid, update.effective_user.id)), prefix="✅ Saved.\n\n")
        if "address" in data or "chain" in data:
            found = await app.disp.scan_recent(await app.db.get_watch(wid))
            if found:
                await update.effective_chat.send_message(f"🔎 Already deployed recently: {found} match(es), alert coming now.")
    elif kind == "lp_add":
        lid = await app.db.add_launchpad(data)
        await app.disp.reload_launchpads()
        await show_new(update, *(await screen_lp_item(app, lid)), prefix="✅ Launchpad added.\n\n")
    elif kind == "lp_edit":
        lid = fl["id"]
        for f, v in data.items():
            await app.db.update_launchpad(lid, f, v)
        await app.disp.reload_launchpads()
        await show_new(update, *(await screen_lp_item(app, lid)), prefix="✅ Saved.\n\n")
    elif kind == "tz":
        await app.db.set_setting("timezone", data["tz"])
        await app.disp.reload_settings()
        await show_new(update, *(await screen_settings(app)), prefix="✅ Time zone updated.\n\n")


async def show_new(update: Update, text: str, kb: KB, prefix: str = "") -> None:
    await show(update, prefix + text, kb)


def owns(w: Optional[dict], uid: Optional[int]) -> bool:
    """Shared team watchlist: every authorised user (the auth gate already checked) may manage every entry."""
    return bool(w)


def start_flow(ctx, kind: str, steps: list[str], **extra) -> None:
    ctx.user_data["flow"] = {"kind": kind, "steps": steps, "i": 0, "data": {}, **extra}


# ============================================================== handlers
async def cmd_start(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    ctx.user_data.pop("flow", None)
    text, kb = await screen_main(app_of(ctx), update.effective_user.id if update.effective_user else None)
    await update.effective_chat.send_message(text, parse_mode=ParseMode.HTML, reply_markup=kb)


def cmd_screen(name: str):
    async def handler(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        ctx.user_data.pop("flow", None)
        text, kb = await render(name, app_of(ctx), update.effective_user.id if update.effective_user else None)
        await update.effective_chat.send_message(text, parse_mode=ParseMode.HTML, reply_markup=kb,
                                                 disable_web_page_preview=True)
    return handler


async def cmd_cancel(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    had = ctx.user_data.pop("flow", None)
    await update.effective_chat.send_message("Cancelled." if had else "Nothing to cancel.")
    await cmd_start(update, ctx)


async def cmd_addtoken(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    ctx.user_data.pop("flow", None)
    text, kb = await screen_watch_add(app_of(ctx))
    await update.effective_chat.send_message(text, parse_mode=ParseMode.HTML, reply_markup=kb)


def cmd_chainwatch(chain: str):
    async def handler(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        app = app_of(ctx)
        if chain not in app.cfg.chains:
            await update.effective_chat.send_message("That blockchain is not configured on this bot.")
            return
        start_flow(ctx, "watch_add", WATCH_STEPS, chain=chain)
        await flow_prompt(update, ctx, app)
    return handler


def parse_usernames(text: str) -> list[str]:
    return [u.lstrip("@").lower() for u in re.findall(r"@?[A-Za-z][A-Za-z0-9_]{3,31}", text or "")]


async def cmd_share(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """/share @user1 @user2: these users may use the bot and also receive your watchlist alerts."""
    app = app_of(ctx)    # every team member has the same permissions, including managing the team
    names = parse_usernames(" ".join(ctx.args or []))
    if not names:   # no names: show who is on the team and whether each has connected
        await update.effective_chat.send_message(*share_summary(app, "Add people with /share @username1 @username2"),
                                                 parse_mode=ParseMode.HTML)
        return
    cur = app.disp.share_usernames
    await app.db.set_setting("share_usernames", ",".join(dict.fromkeys(cur + names)))
    await app.disp.reload_settings()
    await update.effective_chat.send_message(*share_summary(app, "✅ Added."), parse_mode=ParseMode.HTML)


async def cmd_unshare(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    app = app_of(ctx)
    names = set(parse_usernames(" ".join(ctx.args or [])))
    await app.db.set_setting("share_usernames", ",".join(u for u in app.disp.share_usernames if u not in names))
    await app.disp.reload_settings()
    await update.effective_chat.send_message(*share_summary(app, "✅ Removed."), parse_mode=ParseMode.HTML)


def share_summary(app: App, head: str) -> tuple[str]:
    names = app.disp.share_usernames
    members = app.disp.share_members
    lines = [head, "", "<b>Team members with full access</b> (same watchlist, alerts and commands):"]
    lines += [f"• @{esc(n)}: " + ("✅ connected" if n in members else "⏳ hasn't tapped Start yet") for n in names] \
        or ["<i>nobody yet</i>"]
    lines.append("\nEach person must open this bot and tap <b>Start</b> once. Telegram doesn't let a bot "
                 "message anyone who hasn't done that. Remove someone with /unshare @username")
    return ("\n".join(lines),)


async def cmd_check(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    """/check <address>: did the bot see this token, how was it created, and does it match the watchlist?"""
    import asyncio
    from .dispatcher import match_reason
    app = app_of(ctx)
    addr = (ctx.args or [""])[0].strip()
    if not addr:
        await update.effective_chat.send_message("Usage: /check <contract or mint address>")
        return
    tz = app.disp.s("timezone", "UTC")
    deps = await app.db.get_deployment_by_address(addr)
    watch = await app.db.list_watch()
    if deps:
        for dep in deps:
            c = app.chain(dep.chain)
            lines = ["🔎 <b>The bot saw this token</b>\n", format_deployment(dep, c, tz), "", "<b>Watchlist check:</b>"]
            hits = [(w, match_reason(w, dep)) for w in watch]
            hits = [(w, r) for w, r in hits if r]
            if hits:
                lines += [f"✅ matches <b>{esc(w['name'])}</b> (${esc(w['symbol'])}): {esc(r)}" for w, r in hits]
                lines.append("<i>If no alert arrived: it was detected before this token was added, or alerts were off.</i>")
            elif not dep.name and not dep.symbol:
                lines.append("⚠️ Name and ticker could not be read from the chain yet, so it could not be matched.")
            else:
                lines.append("❌ No watchlist entry matches this name or ticker.")
            await update.effective_chat.send_message("\n".join(lines)[:4000], parse_mode=ParseMode.HTML,
                                                     disable_web_page_preview=True)
        return
    # not in the database: ask the EVM chains whether a contract exists at this address
    found = []
    if addr.startswith("0x") and len(addr) == 42:
        for key, m in app.monitors.items():
            rpc = getattr(m, "rpc", None)
            if rpc is None or m.cfg.type != "evm":
                continue
            try:
                code = await asyncio.wait_for(rpc.request("eth_getCode", [addr.lower(), "latest"]), 5)
                if code and code not in ("0x", "0x0"):
                    meta = await asyncio.wait_for(m.probe_metadata(addr.lower()), 8)
                    found.append(f"• {esc(chain_label(m.cfg, key))}: {esc(meta.get('name') or '?')} "
                                 f"(${esc(meta.get('symbol') or '?')})")
            except Exception:  # noqa: BLE001
                continue
    text = "🔎 <b>The bot has not seen this token being created.</b>\n\n"
    if found:
        text += "It exists on:\n" + "\n".join(found) + "\n\n"
    text += ("Common reasons: it was created before the bot was running or updated, the chain monitor was "
             "offline at that moment (see /status), or the token was created without minting its supply. "
             "Please send this result to support so the detector can be improved.")
    await update.effective_chat.send_message(text, parse_mode=ParseMode.HTML)


async def cmd_addlaunchpad(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    start_flow(ctx, "lp_add", LP_STEPS)
    await flow_prompt(update, ctx, app_of(ctx))


async def cmd_help(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    await update.effective_chat.send_message(
        "<b>How it works</b>\nAdd a token (name + ticker). The bot scans every new deployment on all chains and "
        "alerts you only when one matches your watchlist. Nothing else is sent.\n\n"
        "<b>Commands</b>\n/menu: main menu\n/corewatch · /bscwatch · /ethwatch · /solwatch · /rhwatch · /basewatch: watch a token on that chain\n"
        "/mywatchlist: my watchlist\n/addtoken: add a token (choose the chain)\n"
        "/share @user: add a person to the team · /unshare @user\n"
        "/check &lt;address&gt;: did the bot see this token, and does it match the watchlist?\n/launchpads: upcoming launchpads\n/addlaunchpad: add a launchpad\n"
        "/chains: supported blockchains\n/settings: settings\n/status: monitoring status\n/cancel: cancel the current step\n\n"
        "<b>Alert stages</b>\n(Pending mempool transactions are never reported as deployments.)\n"
        "📦 In block: included in a block, not yet confirmed\n✅ Confirmed: passed the chain's confirmation rule\n"
        "⚠️ Dropped: reorganised out, replaced or never mined", parse_mode=ParseMode.HTML)


async def on_text(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    app = app_of(ctx)
    fl = ctx.user_data.get("flow")
    if not fl:
        await update.effective_chat.send_message("Use the menu below, or /help for commands.")
        await cmd_start(update, ctx)
        return
    if fl["kind"] == "tz":
        tz = update.effective_message.text.strip()
        if tzinfo(tz).__class__.__name__ != "ZoneInfo" and tz.upper() != "UTC":
            await update.effective_chat.send_message("Unknown time zone. Use a name like Africa/Lagos, Europe/London or UTC.")
            return
        fl["data"]["tz"] = tz
        await flow_finish(update, ctx, app)
        return
    await flow_accept(update, ctx, app, update.effective_message.text or "")


async def on_callback(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    q = update.callback_query
    app = app_of(ctx)
    data = q.data or ""
    parts = data.split(":")
    note: Optional[str] = None
    uid = update.effective_user.id if update.effective_user else None
    try:
        if parts[0] == "m":
            ctx.user_data.pop("flow", None)
            await show(update, *(await render(parts[1], app, uid)))

        # ---- flows
        elif parts[0] == "f":
            fl = ctx.user_data.get("flow")
            if not fl:
                note = "This step has expired."
            elif parts[1] == "cancel":
                ctx.user_data.pop("flow", None)
                back = "m:watch" if fl["kind"].startswith("watch") else ("m:lp" if fl["kind"].startswith("lp") else "m:settings")
                await show(update, "Cancelled.", KB([[B("⬅️ Back", callback_data=back), HOME]]))
            elif parts[1] == "skip":
                if fl["steps"][fl["i"]] in OPTIONAL:
                    await flow_accept(update, ctx, app, None, from_button=True)
            elif parts[1] == "ch" and fl["steps"][fl["i"]] == "chain":
                if parts[2] in app.cfg.chains or (parts[2] == "any" and fl["kind"].startswith("watch")):
                    await flow_accept(update, ctx, app, parts[2], from_button=True)
            elif parts[1] == "st" and fl["steps"][fl["i"]] == "status" and parts[2] in STATUS_EMOJI:
                await flow_accept(update, ctx, app, parts[2], from_button=True)

        # ---- deployments
        elif parts[0] == "d" and parts[1] == "r":
            await show(update, *(await screen_recent(app, parts[2])))
        elif parts[0] == "d" and parts[1] == "v":
            dep = await app.db.get_deployment(int(parts[2]))
            if dep:
                c = app.chain(dep.chain)
                kb = deployment_markup(dep, c)
                kb = KB(list(kb.inline_keyboard) + [[B("⬅️ Back", callback_data="d:r:all"), HOME]])
                await show(update, format_deployment(dep, c, app.disp.s("timezone", "UTC")), kb)
        elif parts[0] == "qw":
            dep = await app.db.get_deployment(int(parts[1]))
            if dep:
                existing = [w for w in await app.db.list_watch(dep.chain) if w.get("address") == dep.address]
                if existing:
                    note = "Already in your watchlist."
                else:
                    await app.db.add_watch(dep.name or "Unknown", (dep.symbol or "?").upper(), dep.chain, dep.address,
                                           user_id=uid)
                    await app.disp.reload_watch()
                    note = "👀 Added to your watchlist."
        elif parts[0] == "wt":
            wid, dep_id = int(parts[1]), int(parts[2])
            dep = await app.db.get_deployment(dep_id)
            w = await app.db.get_watch(wid)
            if dep and w and owns(w, uid):
                await app.db.update_watch(wid, "address", dep.address)
                await app.disp.reload_watch()
                note = "📍 Now tracking this contract's activity. New deployments with this name/ticker still alert."
        elif parts[0] == "wd":
            wid, dep_id = int(parts[1]), int(parts[2])
            dep = await app.db.get_deployment(dep_id)
            w = await app.db.get_watch(wid)
            if dep and w and owns(w, uid) and dep.deployer:
                await app.db.update_watch(wid, "deployer", dep.deployer)
                await app.db.update_watch(wid, "chain", dep.chain)
                await app.disp.reload_watch()
                note = "👤 Locked: only this deployer on this chain will alert you now."

        # ---- watchlist
        elif parts[0] == "w" and len(parts) > 2 and parts[1] != "addc" and not owns(await app.db.get_watch(int(parts[2])), uid):
            note = "That token is no longer on the watchlist."
            await show(update, *(await screen_watch(app, uid)))
        elif parts[0] == "w":
            if parts[1] == "add":
                ctx.user_data.pop("flow", None)
                await show(update, *(await screen_watch_add(app)))
            elif parts[1] == "addc":
                chain = parts[2] if parts[2] in app.cfg.chains else "any"
                start_flow(ctx, "watch_add", WATCH_STEPS, chain=chain)
                await flow_prompt(update, ctx, app)
            elif parts[1] == "v":
                await show(update, *(await screen_watch_item(app, int(parts[2]), uid)))
            elif parts[1] == "e":
                wid, field = int(parts[2]), parts[3]
                w = await app.db.get_watch(wid)
                if w and field == "address" and w.get("chain") in (None, "", "any"):
                    note = "Pick the chain first (⛓️ Chain), then set the contract address."
                elif w:
                    start_flow(ctx, "watch_edit", [field], id=wid, chain=w["chain"])
                    await flow_prompt(update, ctx, app)
            elif parts[1] == "d":
                wid = int(parts[2])
                await show(update, "Remove this token from the team watchlist? It disappears for everyone.",
                           KB([[B("🗑 Yes, remove", callback_data=f"w:dd:{wid}"), B("Cancel", callback_data=f"w:v:{wid}")]]))
            elif parts[1] == "dd":
                await app.db.delete_watch(int(parts[2]))
                await app.disp.reload_watch()
                await show(update, *(await screen_watch(app, uid)))
                note = "Removed from the team watchlist. No more alerts for this token."

        # ---- launchpads
        elif parts[0] == "lp":
            if parts[1] == "add":
                start_flow(ctx, "lp_add", LP_STEPS)
                await flow_prompt(update, ctx, app)
            elif parts[1] == "v":
                await show(update, *(await screen_lp_item(app, int(parts[2]))))
            elif parts[1] == "e":
                lid, field = int(parts[2]), parts[3]
                lp = await app.db.get_launchpad(lid)
                if lp:
                    start_flow(ctx, "lp_edit", [field], id=lid, chain=lp["chain"])
                    await flow_prompt(update, ctx, app)
            elif parts[1] == "s":
                lid, status = int(parts[2]), parts[3]
                lp = await app.db.get_launchpad(lid)
                if lp and lp["status"] != status:
                    await app.db.update_launchpad(lid, "status", status)
                    await app.disp.reload_launchpads()
                    c = app.chain(lp["chain"])
                    await app.disp.notify(
                        f"{STATUS_EMOJI[status]} <b>{esc(lp['name'])}</b> ({esc(chain_label(c, lp['chain']))}) changed from "
                        f"<b>{esc(lp['status'])}</b> to <b>{esc(status)}</b>.", priority=True)
                await show(update, *(await screen_lp_item(app, lid)))
            elif parts[1] == "d":
                lid = int(parts[2])
                await show(update, "Delete this launchpad?",
                           KB([[B("🗑 Yes, delete", callback_data=f"lp:dd:{lid}"), B("Cancel", callback_data=f"lp:v:{lid}")]]))
            elif parts[1] == "dd":
                await app.db.delete_launchpad(int(parts[2]))
                await app.disp.reload_launchpads()
                await show(update, *(await screen_lp(app)))
                note = "Deleted."

        # ---- settings
        elif parts[0] == "s":
            if parts[1] == "t":
                key = parts[2]
                cur = app.disp.s(key, "1")
                await app.db.set_setting(key, "0" if cur == "1" else "1")
                await app.disp.reload_settings()
                back = parts[3] if len(parts) > 3 else "settings"
                await show(update, *(await render(back, app, uid)))
            elif parts[1] == "thr":
                cur = app.disp.s("watch_throttle_sec", "60")
                nxt = THROTTLES[(THROTTLES.index(cur) + 1) % len(THROTTLES)] if cur in THROTTLES else "60"
                await app.db.set_setting("watch_throttle_sec", nxt)
                await app.disp.reload_settings()
                await show(update, *(await screen_settings(app)))
            elif parts[1] == "tz":
                start_flow(ctx, "tz", ["tz"])
                await show(update, "🌍 Send your time zone name, for example <code>Africa/Lagos</code>, "
                                   "<code>Europe/London</code>, <code>America/New_York</code> or <code>UTC</code>.",
                           KB([[B("✖️ Cancel", callback_data="f:cancel")]]))

        # ---- chains
        elif parts[0] == "c" and parts[1] == "t":
            key = parts[2]
            await app.set_chain_enabled(key, not app.chain_enabled(key))
            await show(update, *(await screen_chains(app)))
        elif data == "noop":
            pass
    finally:
        try:
            await q.answer(note)
        except BadRequest:
            pass


async def on_error(update: object, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    log.error("handler error", exc_info=ctx.error)


def register(application: Application) -> None:
    application.add_handler(TypeHandler(Update, auth_gate), group=-1)
    application.add_handler(CommandHandler(["start", "menu"], cmd_start))
    application.add_handler(CommandHandler(["watchlist", "mywatchlist"], cmd_screen("watch")))
    for cmd, chain in WATCH_COMMANDS.items():
        application.add_handler(CommandHandler(cmd, cmd_chainwatch(chain)))
    application.add_handler(CommandHandler("share", cmd_share))
    application.add_handler(CommandHandler("check", cmd_check))
    application.add_handler(CommandHandler("unshare", cmd_unshare))
    application.add_handler(CommandHandler("launchpads", cmd_screen("lp")))
    application.add_handler(CommandHandler("chains", cmd_screen("chains")))
    application.add_handler(CommandHandler("settings", cmd_screen("settings")))
    application.add_handler(CommandHandler("status", cmd_screen("status")))
    application.add_handler(CommandHandler("addtoken", cmd_addtoken))
    application.add_handler(CommandHandler("addlaunchpad", cmd_addlaunchpad))
    application.add_handler(CommandHandler("cancel", cmd_cancel))
    application.add_handler(CommandHandler("help", cmd_help))
    application.add_handler(CallbackQueryHandler(on_callback))
    application.add_handler(MessageHandler(filters.TEXT & ~filters.COMMAND, on_text))
    application.add_error_handler(on_error)


BOT_COMMANDS = [
    BotCommand("menu", "Main menu"),
    BotCommand("corewatch", "Watch a Core Chain token"), BotCommand("bscwatch", "Watch a BSC / BEP20 token"),
    BotCommand("ethwatch", "Watch an Ethereum token"), BotCommand("solwatch", "Watch a Solana token"),
    BotCommand("rhwatch", "Watch a Robinhood Chain token"),
    BotCommand("basewatch", "Watch a Base token"),
    BotCommand("mywatchlist", "My Watchlist"), BotCommand("check", "Check a token address"), BotCommand("addtoken", "Add Token to Watchlist (any chain)"),
    BotCommand("launchpads", "Upcoming launchpads"), BotCommand("addlaunchpad", "Add a launchpad"),
    BotCommand("chains", "Supported blockchains"), BotCommand("settings", "Settings"),
    BotCommand("status", "Monitoring status"), BotCommand("help", "Help"), BotCommand("cancel", "Cancel current step"),
]
