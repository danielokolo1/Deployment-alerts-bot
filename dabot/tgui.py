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
from .dispatcher import deployment_markup
from .fmt import CHAIN_EMOJI, ago, chain_label, esc, fmt_time, format_deployment, short, tzinfo
from .models import STATE_EMOJI, ChainState, Stage

log = logging.getLogger(__name__)

STATUS_EMOJI = {"Upcoming": "🗓", "Live": "🟢", "Completed": "✅"}
STAGE_EMOJI = {Stage.PENDING: "⏳", Stage.INCLUDED: "📦", Stage.CONFIRMED: "✅", Stage.DROPPED: "⚠️"}
HOME = B("🏠 Main menu", callback_data="m:main")

WATCH_FIELDS = {"name": "Token name", "symbol": "Ticker", "chain": "Blockchain", "address": "Contract / mint address"}
LP_FIELDS = {"name": "Launchpad name", "chain": "Blockchain", "website": "Official website", "twitter": "X (Twitter) link",
             "launch_at": "Expected launch date", "status": "Launch status", "notes": "Notes",
             "watch_address": "Auto-detect address"}
WATCH_STEPS = ["name", "symbol", "chain", "address"]
LP_STEPS = ["name", "chain", "website", "twitter", "launch_at", "status", "notes", "watch_address"]
OPTIONAL = {"address", "website", "twitter", "launch_at", "notes", "watch_address"}

PROMPTS = {
    "name": "Send the <b>{label}</b>.",
    "symbol": "Send the <b>ticker</b> (for example <code>PEPE</code>).",
    "chain": "Choose the <b>blockchain</b>:",
    "address": "Send the <b>contract address</b> (EVM <code>0x…</code> or Solana mint).\n"
               "Optional, but recommended: with it you get on-chain activity alerts. Without it, you get an alert "
               "when a new token with this ticker or name is deployed.",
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
async def auth_gate(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    app = app_of(ctx)
    user = update.effective_user
    if user is None or user.id not in app.cfg.admin_ids:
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
async def screen_main(app: App) -> tuple[str, KB]:
    online = sum(1 for m in app.monitors.values() if m.status.state == ChainState.ONLINE)
    today = await app.db.count_deployments(since=time.time() - 86400)
    text = ("🤖 <b>Multi-Chain Deployment Alerts</b>\n\n"
            f"⛓️ Chains online: <b>{online}/{len(app.monitors)}</b>\n"
            f"🔔 Alerts: <b>{'ON' if app.disp.on('alerts_enabled') else 'OFF'}</b>"
            f" · {'tokens only' if app.disp.on('tokens_only') else 'all contracts'}\n"
            f"🚀 Deployments detected (24h): <b>{today:,}</b>\n\nChoose a section:")
    kb = KB([
        [B("🚀 New Deployment Alerts", callback_data="m:alerts")],
        [B("👀 My Token Watchlist", callback_data="m:watch"), B("🎯 Upcoming Launchpads", callback_data="m:lp")],
        [B("⛓️ Supported Blockchains", callback_data="m:chains"), B("⚙️ Settings", callback_data="m:settings")],
        [B("📊 Monitoring Status", callback_data="m:status")],
    ])
    return text, kb


async def screen_alerts(app: App) -> tuple[str, KB]:
    d = app.disp
    lines = ["🚀 <b>New Deployment Alerts</b>\n",
             f"Alerts: <b>{onoff(d.on('alerts_enabled'))}</b>",
             f"Mode: <b>{'Tokens only' if d.on('tokens_only') else 'All contracts'}</b>",
             f"Pending (mempool) alerts: <b>{onoff(d.on('show_pending'))}</b>",
             "\n<b>Alerts per chain</b> (tap to toggle):"]
    rows = [[B(f"🔔 Alerts {onoff(d.on('alerts_enabled'))}", callback_data="s:t:alerts_enabled")],
            [B("🪙 Tokens only" if d.on("tokens_only") else "📄 All contracts", callback_data="s:t:tokens_only"),
             B(f"⏳ Pending {onoff(d.on('show_pending'))}", callback_data="s:t:show_pending")]]
    chain_btns = []
    for k, c in app.cfg.chains.items():
        on = d.s(f"chain_{k}_alerts", "1") == "1"
        chain_btns.append(B(f"{CHAIN_EMOJI.get(k, '⛓️')} {c.short} {'✅' if on else '❌'}", callback_data=f"s:t:chain_{k}_alerts"))
    rows += [chain_btns[i:i + 3] for i in range(0, len(chain_btns), 3)]
    rows.append([B("📜 Recent deployments", callback_data="d:r:all")])
    rows.append([HOME])
    return "\n".join(lines), KB(rows)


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
    rows.append([B("⬅️ Back", callback_data="m:alerts"), HOME])
    return "\n".join(lines), KB(rows)


async def screen_watch(app: App) -> tuple[str, KB]:
    items = await app.db.list_watch()
    lines = ["👀 <b>My Token Watchlist</b>\n"]
    if not items:
        lines.append("<i>No tokens yet. Tap ➕ to add one.</i>")
    rows = []
    for w in items:
        tracked = "📍" if w.get("address") else "🔎"
        lines.append(f"{tracked} {CHAIN_EMOJI.get(w['chain'], '')} <b>{esc(w['name'])}</b> (${esc(w['symbol'])})")
        rows.append([B(f"{CHAIN_EMOJI.get(w['chain'], '')} ${w['symbol']} · {w['name']}"[:60], callback_data=f"w:v:{w['id']}")])
    lines.append("\n📍 = tracking on-chain activity · 🔎 = waiting for a matching deployment")
    rows.append([B("➕ Add token", callback_data="w:add")])
    rows.append([HOME])
    return "\n".join(lines), KB(rows)


async def screen_watch_item(app: App, wid: int) -> tuple[str, KB]:
    w = await app.db.get_watch(wid)
    if not w:
        return "That token is no longer in your watchlist.", KB([[B("⬅️ Back", callback_data="m:watch")]])
    c = app.chain(w["chain"])
    addr = f"<code>{esc(w['address'])}</code>" if w.get("address") else "<i>not set (alerting on ticker/name matches)</i>"
    text = (f"👀 <b>{esc(w['name'])}</b> (${esc(w['symbol'])})\n\n"
            f"<b>Blockchain:</b> {esc(chain_label(c, w['chain']))}\n"
            f"<b>Address:</b> {addr}\n"
            f"<b>Added:</b> {fmt_time(w['created_at'], app.disp.s('timezone', 'UTC'), False)}\n"
            f"<b>Last activity alert:</b> {ago(w.get('last_activity_at'))}")
    rows = [[B("✏️ Name", callback_data=f"w:e:{wid}:name"), B("✏️ Ticker", callback_data=f"w:e:{wid}:symbol")],
            [B("✏️ Chain", callback_data=f"w:e:{wid}:chain"), B("✏️ Address", callback_data=f"w:e:{wid}:address")]]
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
            f"🔔 Deployment alerts: <b>{onoff(d.on('alerts_enabled'))}</b>\n"
            f"🪙 Alert on: <b>{'tokens only' if d.on('tokens_only') else 'all contracts'}</b>\n"
            f"⏳ Pending (mempool) alerts: <b>{onoff(d.on('show_pending'))}</b>\n"
            f"✏️ Update alerts as stage changes: <b>{onoff(d.on('stage_updates'))}</b>\n"
            f"👀 Watchlist activity summary at most every <b>{int(thr) // 60 if int(thr) >= 60 else thr}"
            f"{'m' if int(thr) >= 60 else 's'}</b>\n"
            f"⏰ Launch reminders: 24h <b>{onoff(d.on('reminder_24h'))}</b> · 1h <b>{onoff(d.on('reminder_1h'))}</b>\n"
            f"🌍 Time zone: <b>{esc(d.s('timezone', 'UTC'))}</b>\n\n"
            f"Admins: {', '.join(str(a) for a in app.cfg.admin_ids)}")
    kb = KB([
        [B(f"🔔 Alerts {onoff(d.on('alerts_enabled'))}", callback_data="s:t:alerts_enabled:settings"),
         B("🪙 Tokens only" if d.on("tokens_only") else "📄 All contracts", callback_data="s:t:tokens_only:settings")],
        [B(f"⏳ Pending {onoff(d.on('show_pending'))}", callback_data="s:t:show_pending:settings"),
         B(f"✏️ Stage updates {onoff(d.on('stage_updates'))}", callback_data="s:t:stage_updates:settings")],
        [B("👀 Activity summary interval", callback_data="s:thr")],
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
              f"🚀 Deployments detected: <b>{total:,}</b> total · <b>{day:,}</b> in 24h",
              f"👀 Watched tokens: <b>{watch}</b>",
              f"🎯 Launchpads: <b>{upcoming}</b> upcoming · <b>{live}</b> live",
              f"🕒 Last successful update: <b>{ago(last_any)}</b>",
              f"📨 Telegram messages sent since start: {app.disp.sent_count:,}"]
    errs = await db.recent_errors(5)
    if errs:
        lines.append("\n<b>Recent errors</b>")
        for e in errs:
            lines.append(f"• {ago(e['ts'])} [{esc(e['chain'] or '-')}] {esc(e['message'][:140])}")
    lines.append("\n🟢 Online · 🟠 Reconnecting · 🔴 Offline · ⚪ Disabled")
    return "\n".join(lines), KB([[B("🔄 Refresh", callback_data="m:status"), HOME]])


SCREENS = {"main": screen_main, "alerts": screen_alerts, "watch": screen_watch, "lp": screen_lp,
           "chains": screen_chains, "settings": screen_settings, "status": screen_status}


# ============================================================== flows
def flow_kb(field: str, optional: bool, app: App) -> KB:
    rows = []
    if field == "chain":
        rows = chain_picker(app)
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
    title = {"watch_add": "➕ Add token", "lp_add": "➕ Add launchpad"}.get(fl["kind"], "✏️ Edit")
    progress = f" ({fl['i'] + 1}/{len(fl['steps'])})" if fl["kind"].endswith("_add") else ""
    optional = field in OPTIONAL
    if fl["kind"].endswith("_edit") and optional:
        prompt += "\nSend <code>-</code> to clear it."
    await show(update, f"<b>{title}{progress}</b>\n\n{prompt}", flow_kb(field, optional and fl["kind"].endswith("_add"), app))


async def flow_accept(update: Update, ctx, app: App, value: Any, from_button: bool = False) -> None:
    """Store a value for the current step; validate; advance or finish."""
    fl = ctx.user_data["flow"]
    field = fl["steps"][fl["i"]]
    chain = fl["data"].get("chain") or fl.get("chain")
    if isinstance(value, str) and not from_button:
        v = value.strip()
        if fl["kind"].endswith("_edit") and v == "-" and field in OPTIONAL:
            value = None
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
        wid = await app.db.add_watch(data["name"], data["symbol"], data["chain"], data.get("address"))
        await app.disp.reload_watch()
        await show_new(update, *(await screen_watch_item(app, wid)), prefix="✅ Added to your watchlist.\n\n")
    elif kind == "watch_edit":
        wid = fl["id"]
        for f, v in data.items():
            await app.db.update_watch(wid, f, v)
        if "chain" in data:  # address format depends on chain
            w = await app.db.get_watch(wid)
            if w.get("address") and not valid_address(app, w["chain"], w["address"]):
                await app.db.update_watch(wid, "address", None)
        await app.disp.reload_watch()
        await show_new(update, *(await screen_watch_item(app, wid)), prefix="✅ Saved.\n\n")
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


def start_flow(ctx, kind: str, steps: list[str], **extra) -> None:
    ctx.user_data["flow"] = {"kind": kind, "steps": steps, "i": 0, "data": {}, **extra}


# ============================================================== handlers
async def cmd_start(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    ctx.user_data.pop("flow", None)
    text, kb = await screen_main(app_of(ctx))
    await update.effective_chat.send_message(text, parse_mode=ParseMode.HTML, reply_markup=kb)


def cmd_screen(name: str):
    async def handler(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
        ctx.user_data.pop("flow", None)
        text, kb = await SCREENS[name](app_of(ctx))
        await update.effective_chat.send_message(text, parse_mode=ParseMode.HTML, reply_markup=kb,
                                                 disable_web_page_preview=True)
    return handler


async def cmd_cancel(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    had = ctx.user_data.pop("flow", None)
    await update.effective_chat.send_message("Cancelled." if had else "Nothing to cancel.")
    await cmd_start(update, ctx)


async def cmd_addtoken(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    start_flow(ctx, "watch_add", WATCH_STEPS)
    await flow_prompt(update, ctx, app_of(ctx))


async def cmd_addlaunchpad(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    start_flow(ctx, "lp_add", LP_STEPS)
    await flow_prompt(update, ctx, app_of(ctx))


async def cmd_help(update: Update, ctx: ContextTypes.DEFAULT_TYPE) -> None:
    await update.effective_chat.send_message(
        "<b>Commands</b>\n/menu: main menu\n/alerts: deployment alerts\n/watchlist: your token watchlist\n"
        "/addtoken: add a token to watch\n/launchpads: upcoming launchpads\n/addlaunchpad: add a launchpad\n"
        "/chains: supported blockchains\n/settings: settings\n/status: monitoring status\n/cancel: cancel the current step\n\n"
        "<b>Alert stages</b>\n⏳ Pending: seen in the mempool, not in a block, may never deploy\n"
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
    try:
        if parts[0] == "m":
            ctx.user_data.pop("flow", None)
            await show(update, *(await SCREENS[parts[1]](app)))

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
                if parts[2] in app.cfg.chains:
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
                    await app.db.add_watch(dep.name or "Unknown", (dep.symbol or "?").upper(), dep.chain, dep.address)
                    await app.disp.reload_watch()
                    note = "👀 Added to your watchlist."
        elif parts[0] == "wt":
            wid, dep_id = int(parts[1]), int(parts[2])
            dep = await app.db.get_deployment(dep_id)
            if dep and await app.db.get_watch(wid):
                await app.db.update_watch(wid, "address", dep.address)
                await app.disp.reload_watch()
                note = "📍 Now tracking this contract."

        # ---- watchlist
        elif parts[0] == "w":
            if parts[1] == "add":
                start_flow(ctx, "watch_add", WATCH_STEPS)
                await flow_prompt(update, ctx, app)
            elif parts[1] == "v":
                await show(update, *(await screen_watch_item(app, int(parts[2]))))
            elif parts[1] == "e":
                wid, field = int(parts[2]), parts[3]
                w = await app.db.get_watch(wid)
                if w:
                    start_flow(ctx, "watch_edit", [field], id=wid, chain=w["chain"])
                    await flow_prompt(update, ctx, app)
            elif parts[1] == "d":
                wid = int(parts[2])
                await show(update, "Remove this token from your watchlist?",
                           KB([[B("🗑 Yes, remove", callback_data=f"w:dd:{wid}"), B("Cancel", callback_data=f"w:v:{wid}")]]))
            elif parts[1] == "dd":
                await app.db.delete_watch(int(parts[2]))
                await app.disp.reload_watch()
                await show(update, *(await screen_watch(app)))
                note = "Removed."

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
                back = parts[3] if len(parts) > 3 else "alerts"
                await show(update, *(await SCREENS[back](app)))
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
    application.add_handler(CommandHandler("alerts", cmd_screen("alerts")))
    application.add_handler(CommandHandler("watchlist", cmd_screen("watch")))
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
    BotCommand("menu", "Main menu"), BotCommand("alerts", "New deployment alerts"),
    BotCommand("watchlist", "My token watchlist"), BotCommand("addtoken", "Add a token to watch"),
    BotCommand("launchpads", "Upcoming launchpads"), BotCommand("addlaunchpad", "Add a launchpad"),
    BotCommand("chains", "Supported blockchains"), BotCommand("settings", "Settings"),
    BotCommand("status", "Monitoring status"), BotCommand("help", "Help"), BotCommand("cancel", "Cancel current step"),
]
