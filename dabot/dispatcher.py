"""Turns monitor events into Telegram messages.

Watchlist-only mode: every chain monitor still detects every new token deployment
(and stores it, de-duplicated on chain+address), but a Telegram alert is sent ONLY when
a deployment matches a token on the team's shared watchlist. The alert goes to every
authorised user (admins + users added with /share). Random deployments are never broadcast.

* Matching uses OR logic: the ticker matches (case-insensitive, "$" and spaces ignored) OR the
  name matches (normalised; equal, or the longer one contains a 5+ character watched name), OR a
  saved contract / mint address is equal. Optional per-entry filters: chain and deployer wallet. Pending (mempool) transactions are never reported as deployments.
* Each (watch entry, deployment) pair is alerted at most once, recorded in the database,
  so restarts never repeat an alert.
* Rate-limited send queue: alerts first, other notices next.
* Watchlist entries with a contract address also get on-chain activity summaries.
* Launchpads: auto-switch Upcoming -> Live when a watched deployer/factory deploys.
"""
from __future__ import annotations

import asyncio
import json
import collections
import logging
import re
import time
from dataclasses import dataclass, field
from typing import Any, Optional

from telegram import Bot, CopyTextButton, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.constants import ParseMode
from telegram.error import BadRequest, Forbidden, RetryAfter, TimedOut, NetworkError

from .config import Config
from .db import Database, norm_address
from .launchpads import deployment_method
from .fmt import chain_label, esc, fmt_time, format_deployment, short
from .models import ActivityEvent, Deployment, Stage

log = logging.getLogger(__name__)


@dataclass
class Outgoing:
    chat_id: int
    text: str
    markup: Optional[InlineKeyboardMarkup] = None
    dep_id: Optional[int] = None      # when set, message id is stored for later edits


@dataclass
class ActivityBucket:
    count: int = 0
    kinds: collections.Counter = field(default_factory=collections.Counter)
    last_tx: Optional[str] = None
    last_block: Optional[int] = None
    first_at: float = 0.0
    last_sent: float = 0.0


def _retry_seconds(e: RetryAfter) -> float:
    ra = e.retry_after
    return (ra.total_seconds() if hasattr(ra, "total_seconds") else float(ra)) + 0.5


def norm_symbol(s: Optional[str]) -> str:
    return re.sub(r"\s+", "", s or "").lstrip("$").upper()


def norm_name(s: Optional[str]) -> str:
    return re.sub(r"[^0-9a-z]", "", (s or "").lower())


def names_match(watch_name: Optional[str], dep_name: Optional[str]) -> bool:
    """Case/space/punctuation-insensitive. Equal names match, and so does a deployed name that contains
    the whole watched name (e.g. watched "Baby Peppin" matches "Baby Peppin Inu") if that has 5+ characters."""
    a, b = norm_name(watch_name), norm_name(dep_name)
    if not a or not b:
        return False
    return a == b or (len(a) >= 5 and a in b)


def _addr(a: Optional[str]) -> str:
    return (a or "").strip().lower() if (a or "").startswith("0x") else (a or "").strip()


def match_reason(w: dict, dep: Deployment) -> Optional[str]:
    """Why this deployment matches the watch entry, or None. Name OR ticker is enough."""
    if w.get("chain") not in (None, "", "any") and w["chain"] != dep.chain:
        return None
    if w.get("address") and _addr(w["address"]) == _addr(dep.address):
        return "Contract address match"
    if w.get("deployer"):
        wd = w["deployer"].lower() if w["deployer"].startswith("0x") else w["deployer"]
        if wd not in {dep.deployer, (dep.deployer or "").lower()}:
            return None
    by_ticker = bool(norm_symbol(dep.symbol)) and norm_symbol(w.get("symbol")) == norm_symbol(dep.symbol)
    by_name = names_match(w.get("name"), dep.name)
    if by_name and by_ticker:
        return "Name match + Ticker match"
    if by_name:
        return "Name match"
    if by_ticker:
        return "Ticker match"
    return None


def watch_matches(w: dict, dep: Deployment) -> bool:
    return match_reason(w, dep) is not None


def format_match(w: dict, dep: Deployment, cfg, tz: str, reason: Optional[str] = None) -> str:
    txl = cfg.explorer_tx(dep.tx_hash) if cfg else ""
    status = "✅ Confirmed" if dep.stage == Stage.CONFIRMED else "📦 In a block, awaiting confirmation"
    na = "<i>not available</i>"
    method, lp = deployment_method(dep, cfg)
    addr_label = "Mint Address" if cfg and cfg.type == "solana" else "Contract Address"
    lines = ["🚀 <b>NEW TOKEN DEPLOYMENT DETECTED</b>", "",
             f"<b>Token Name:</b> {esc(dep.name) or na}",
             f"<b>Ticker:</b> {('$' + esc(dep.symbol)) if dep.symbol else na}",
             f"<b>Network:</b> {esc(chain_label(cfg, dep.chain))}",
             f"<b>Deployment Method:</b> {'🏭 Launchpad' if method == 'Launchpad' else '📜 Traditional'}",
             f"<b>Launchpad Name:</b> {esc(lp) if lp else ('-' if method == 'Traditional' else na)}",
             f"<b>{addr_label}:</b> <code>{esc(dep.address)}</code>",
             f"<b>Deployer / Creator:</b> <code>{esc(dep.deployer or 'unknown')}</code>",
             f"<b>Transaction:</b> <a href=\"{esc(txl)}\">{esc(short(dep.tx_hash, 8))}</a>",
             f"<b>Detection Time:</b> {fmt_time(dep.detected_at, tz)}",
             f"<b>Status:</b> {status}", "",
             f"🎯 <b>Matching Reason:</b> {esc(reason or match_reason(w, dep) or '-')}",
             f"<b>Watched:</b> {esc(w.get('name')) or na} / {('$' + esc(w.get('symbol'))) if w.get('symbol') else na}"]
    lines.append("\n<i>Every new deployment with this name or ticker is alerted. Anyone can copy a name or "
                 "ticker, so check the deployer before you buy.</i>")
    return "\n".join(lines)


def match_markup(w: dict, dep: Deployment, cfg) -> InlineKeyboardMarkup:
    rows = []
    if cfg:
        rows.append([InlineKeyboardButton("🔍 Explorer", url=cfg.explorer_address(dep.address)),
                     InlineKeyboardButton("🧾 Transaction", url=cfg.explorer_tx(dep.tx_hash))])
    rows.append([InlineKeyboardButton("📋 Copy address", copy_text=CopyTextButton(dep.address[:256]))])
    extra = []
    if not w.get("address"):
        extra.append(InlineKeyboardButton("📍 Track activity", callback_data=f"wt:{w['id']}:{dep.id}"))
    if extra:
        rows.append(extra)
    return InlineKeyboardMarkup(rows)


def deployment_markup(dep: Deployment, cfg) -> InlineKeyboardMarkup:
    rows = []
    if cfg:
        rows.append([InlineKeyboardButton("🔍 Explorer", url=cfg.explorer_address(dep.address)),
                     InlineKeyboardButton("🧾 Transaction", url=cfg.explorer_tx(dep.tx_hash))])
    row2 = [InlineKeyboardButton("📋 Copy address", copy_text=CopyTextButton(dep.address[:256]))]
    if dep.id and dep.stage != Stage.DROPPED:
        row2.append(InlineKeyboardButton("👀 Watch", callback_data=f"qw:{dep.id}"))
    rows.append(row2)
    return InlineKeyboardMarkup(rows)


class Dispatcher:
    def __init__(self, cfg: Config, db: Database):
        self.cfg = cfg
        self.db = db
        self.bot: Optional[Bot] = None
        self.settings: dict[str, str] = {}
        self._watch: list[dict] = []
        self._watch_addr: dict[str, set[str]] = {}
        self._watch_by_symbol: dict[str, list[dict]] = {}
        self._watch_by_address: dict[str, list[dict]] = {}
        self.share_ids: list[int] = []
        self._launchpads: list[dict] = []
        self._alerted: set[int] = set()
        self._sending: set[int] = set()
        self._matched: set[tuple[int, int]] = set()
        self._q_new: collections.deque[Outgoing] = collections.deque()
        self._q_info: collections.deque[Outgoing] = collections.deque()
        self._edits: collections.OrderedDict[int, None] = collections.OrderedDict()
        self._wake = asyncio.Event()
        self._buckets: dict[tuple[str, str], ActivityBucket] = {}
        self._last_err: dict[tuple, float] = {}
        self._chat_tokens: dict[int, list[float]] = {}
        self.sent_count = 0
        self.tasks: list[asyncio.Task] = []

    # ---------------------------------------------------------------- setup
    async def load(self) -> None:
        self.settings = await self.db.get_settings()
        if self.settings.get("migr_unlock_watch") != "1":
            # Watch entries alert on EVERY matching deployment. Older versions let an alert button lock an
            # entry to one deployer, which silently hid later deployments by anyone else: remove those locks.
            n = await self.db.clear_watch_deployer_locks()
            if n:
                log.info("removed deployer locks from %s watch entries", n)
            await self.db.set_setting("migr_unlock_watch", "1")
            self.settings["migr_unlock_watch"] = "1"
        await self.reload_shares()
        self._alerted.update(await self.db.recently_alerted_ids(time.time() - 86400))
        await self.reload_watch()
        await self.reload_launchpads()

    async def reload_settings(self) -> None:
        self.settings = await self.db.get_settings()
        await self.reload_shares()

    @property
    def share_usernames(self) -> list[str]:
        return [u for u in self.s("share_usernames", "").split(",") if u]

    async def reload_shares(self) -> None:
        """Telegram ids of the shared users who have opened the bot (a bot can only message users who started it)."""
        names = self.share_usernames
        members = self.share_members
        # usernames are only used to recognise someone the first time they open the bot; from then on
        # access is tied to their permanent Telegram user id (survives username changes)
        found = await self.db.user_ids_for([u for u in names if u not in members])
        if found:
            members.update(found)
        members = {u: i for u, i in members.items() if u in names}
        if members != self.share_members:
            await self.db.set_setting("share_members", json.dumps(members))
            self.settings["share_members"] = json.dumps(members)
        self.share_ids = list(dict.fromkeys(members[u] for u in names if u in members))

    @property
    def share_members(self) -> dict[str, int]:
        """username (as added with /share) -> Telegram user id, learned when that person opens the bot."""
        try:
            return {str(k): int(v) for k, v in json.loads(self.s("share_members", "{}") or "{}").items()}
        except (ValueError, TypeError, AttributeError):
            return {}

    async def reload_watch(self) -> None:
        self._watch = await self.db.list_watch()
        m: dict[str, set[str]] = {}
        for w in self._watch:
            if w.get("address"):
                m.setdefault(w["chain"], set()).add(w["address"])
        self._watch_addr = m
        by_sym: dict[str, list[dict]] = {}
        for w in self._watch:
            by_sym.setdefault(norm_symbol(w["symbol"]), []).append(w)
        self._watch_by_symbol = by_sym
        by_addr: dict[str, list[dict]] = {}
        for w in self._watch:
            if w.get("address"):
                by_addr.setdefault(_addr(w["address"]), []).append(w)
        self._watch_by_address = by_addr

    async def reload_launchpads(self) -> None:
        self._launchpads = await self.db.list_launchpads()

    def start(self, bot: Bot) -> None:
        self.bot = bot
        self.tasks.append(asyncio.create_task(self._sender(), name="tg-sender"))
        self.tasks.append(asyncio.create_task(self._activity_flusher(), name="activity-flusher"))

    async def stop(self) -> None:
        for t in self.tasks:
            t.cancel()
        await asyncio.gather(*self.tasks, return_exceptions=True)

    @property
    def recipients(self) -> list[int]:
        """Everyone on the team (owner + shared users) and any extra alert chats get every bot message."""
        return list(dict.fromkeys(list(self.cfg.admin_ids) + self.share_ids + list(self.cfg.alert_chat_ids)))

    def s(self, key: str, default: str = "1") -> str:
        return self.settings.get(key, default)

    def on(self, key: str) -> bool:
        return self.s(key) == "1"

    # ------------------------------------------------------------ sink API
    def wants_lookups(self) -> bool:
        """Monitors may skip RPC-costly lookups while nobody is watching anything."""
        return bool(self._watch)

    def watched_addresses(self, chain: str) -> set[str]:
        return set(self._watch_addr.get(chain, set()))

    async def on_error(self, chain: str, message: str) -> None:
        key = (chain, message[:80])
        now = time.time()
        if now - self._last_err.get(key, 0) < 60:
            return
        self._last_err[key] = now
        await self.db.log_error(chain, message)

    async def on_deployment(self, dep: Deployment) -> None:
        stored, is_new, stage_changed, meta_changed = await self.db.upsert_deployment(dep)
        if not (is_new or stage_changed or meta_changed):
            return
        if stored.stage in (Stage.INCLUDED, Stage.CONFIRMED):
            await self._check_watch_match(stored)
        if (is_new or meta_changed) and stored.stage != Stage.DROPPED:
            await self._check_launchpad(stored)

    async def on_activity(self, ev: ActivityEvent) -> None:
        key = (ev.chain, ev.address)
        b = self._buckets.get(key)
        if b is None:
            b = self._buckets[key] = ActivityBucket()
        if b.count == 0:
            b.first_at = time.time()
        b.count += 1
        b.kinds[ev.kind] += 1
        b.last_tx = ev.tx_hash
        b.last_block = ev.block_number

    # -------------------------------------------------------------- matching
    @property
    def team_chats(self) -> list[int]:
        """Shared team watchlist: every authorised user (admins + shared users who opened the bot)."""
        return list(dict.fromkeys(list(self.cfg.admin_ids) + self.share_ids))

    def chats_for(self, w: dict) -> list[int]:
        return self.team_chats

    async def _check_watch_match(self, dep: Deployment, only: Optional[dict] = None) -> int:
        """Alert the whole team when a shared watch entry matches. Each person gets one alert per deployment."""
        if not self.on("alerts_enabled"):
            return 0
        sent = 0
        delivered: set[int] = set()
        candidates = [only] if only else self._watch
        for w in candidates:
            reason = match_reason(w, dep)
            if reason is None:
                continue
            key = (w["id"], dep.id)
            if key in self._matched:
                continue
            self._matched.add(key)
            if not await self.db.add_watch_hit(w["id"], dep.id, w.get("user_id")):
                continue  # already alerted before (e.g. before a restart)
            ccfg = self.cfg.chains.get(dep.chain)
            text = format_match(w, dep, ccfg, self.s("timezone", "UTC"), reason)
            kb = match_markup(w, dep, ccfg)
            for chat in self.chats_for(w):
                if chat in delivered:
                    continue   # two watch entries matched the same deployment: one alert per person
                delivered.add(chat)
                self._q_new.append(Outgoing(chat, text, kb))
            self._wake.set()
            sent += 1
        return sent

    async def scan_recent(self, w: dict, hours: float = 24) -> int:
        """Run a newly added watch entry against deployments already seen (last `hours`)."""
        n = 0
        deps = await self.db.deployments_since(time.time() - hours * 3600)
        if w.get("address"):
            deps += await self.db.get_deployment_by_address(w["address"])
        for dep in deps:
            if dep.stage in (Stage.INCLUDED, Stage.CONFIRMED) and watch_matches(w, dep):
                n += await self._check_watch_match(dep, only=w)
        return n

    async def _check_launchpad(self, dep: Deployment) -> None:
        for lp in self._launchpads:
            wa = lp.get("watch_address")
            if not wa or lp["status"] != "Upcoming" or lp["chain"] != dep.chain:
                continue
            ccfg = self.cfg.chains.get(dep.chain)
            wa_n = norm_address(ccfg.type if ccfg else "evm", wa)
            if wa_n not in {dep.deployer, dep.factory}:
                continue
            await self.db.update_launchpad(lp["id"], "status", "Live")
            await self.reload_launchpads()
            text = (f"🟢 <b>LAUNCHPAD IS LIVE</b> · {esc(chain_label(ccfg, dep.chain))}\n\n"
                    f"<b>{esc(lp['name'])}</b> changed from Upcoming to <b>Live</b>: its watched address "
                    f"<code>{esc(wa)}</code> just deployed:\n"
                    f"{esc(dep.name or '?')} (${esc(dep.symbol or '?')})\n<code>{esc(dep.address)}</code>")
            await self.notify(text, InlineKeyboardMarkup([[InlineKeyboardButton("🎯 Open launchpad", callback_data=f"lp:v:{lp['id']}")]]),
                              priority=True)

    # ----------------------------------------------------------- activity
    async def _activity_flusher(self) -> None:
        while True:
            await asyncio.sleep(2)
            try:
                await self._flush_activity()
            except Exception:  # noqa: BLE001
                log.exception("activity flush failed")

    async def _flush_activity(self) -> None:
        throttle = float(self.s("watch_throttle_sec", "60") or 60)
        now = time.time()
        for (chain, addr), b in list(self._buckets.items()):
            if b.count == 0 or now - b.last_sent < throttle:
                continue
            w = next((x for x in self._watch if x["chain"] == chain and x.get("address") == addr), None)
            if w is None:
                self._buckets.pop((chain, addr), None)
                continue
            ccfg = self.cfg.chains.get(chain)
            parts = ", ".join(f"{n} {k}{'s' if n > 1 else ''}" for k, n in b.kinds.most_common())
            window = max(1, int(now - b.first_at))
            text = (f"👀 <b>WATCHLIST ACTIVITY</b> · {esc(chain_label(ccfg, chain))}\n\n"
                    f"<b>{esc(w['name'])}</b> (${esc(w['symbol'])})\n"
                    f"{esc(parts)} in the last {window}s\n"
                    f"<b>Latest tx:</b> <a href=\"{esc(ccfg.explorer_tx(b.last_tx)) if ccfg else ''}\">{esc(short(b.last_tx, 8))}</a>"
                    + (f" (block {b.last_block:,})" if b.last_block else ""))
            kb = InlineKeyboardMarkup([[InlineKeyboardButton("🔍 Explorer", url=ccfg.explorer_address(addr))]]) if ccfg else None
            await self.notify(text, kb, chats=self.chats_for(w))
            await self.db.update_watch(w["id"], "last_activity_at", now)
            b.count, b.kinds, b.last_sent = 0, collections.Counter(), now

    # ------------------------------------------------------------- sending
    async def notify(self, text: str, markup: Optional[InlineKeyboardMarkup] = None, priority: bool = False,
                     chats: Optional[list[int]] = None) -> None:
        for chat in (chats if chats is not None else self.recipients):
            (self._q_new if priority else self._q_info).append(Outgoing(chat, text, markup))
        self._wake.set()

    def _take_token(self, chat_id: int) -> float:
        """Token bucket per chat: burst 5, refill 1/s. Returns seconds to wait (0 if ok)."""
        tokens, last = self._chat_tokens.get(chat_id, [5.0, time.time()])
        now = time.time()
        tokens = min(5.0, tokens + (now - last) * 1.0)
        if tokens >= 1.0:
            self._chat_tokens[chat_id] = [tokens - 1.0, now]
            return 0.0
        self._chat_tokens[chat_id] = [tokens, now]
        return 1.0 - tokens

    async def _sender(self) -> None:
        while True:
            if not (self._q_new or self._q_info or self._edits):
                self._wake.clear()
                await self._wake.wait()
            try:
                if self._q_new:
                    await self._send(self._q_new.popleft(), self._q_new)
                elif self._q_info:
                    await self._send(self._q_info.popleft(), self._q_info)
                elif self._edits:
                    dep_id, _ = self._edits.popitem(last=False)
                    await self._edit(dep_id)
            except Exception:  # noqa: BLE001
                log.exception("sender error")
                await asyncio.sleep(1)

    async def _send(self, o: Outgoing, q: collections.deque) -> None:
        wait = self._take_token(o.chat_id)
        if wait > 0:
            q.appendleft(o)
            await asyncio.sleep(wait)
            return
        if o.dep_id:  # render from the database so the newest stage/metadata is what gets sent
            dep = await self.db.get_deployment(o.dep_id)
            if dep is not None:
                ccfg = self.cfg.chains.get(dep.chain)
                o.text = format_deployment(dep, ccfg, self.s("timezone", "UTC"))
                o.markup = deployment_markup(dep, ccfg)
            self._sending.add(o.dep_id)
        try:
            msg = await self.bot.send_message(o.chat_id, o.text, parse_mode=ParseMode.HTML, reply_markup=o.markup,
                                              disable_web_page_preview=True)
            self.sent_count += 1
            if o.dep_id:
                await self.db.save_alert_message(o.dep_id, o.chat_id, msg.message_id)
        except RetryAfter as e:
            q.appendleft(o)
            await asyncio.sleep(_retry_seconds(e))
        except (TimedOut, NetworkError) as e:
            if isinstance(e, BadRequest):
                log.warning("telegram rejected message: %s", e)
                return
            q.appendleft(o)
            await asyncio.sleep(2)
        except Forbidden:
            log.warning("chat %s blocked the bot or never started it", o.chat_id)
        finally:
            if o.dep_id:
                self._sending.discard(o.dep_id)

    async def _edit(self, dep_id: int) -> None:
        dep = await self.db.get_deployment(dep_id)
        if dep is None:
            return
        msgs = await self.db.alert_messages(dep_id)
        if dep_id in self._sending:
            self._edits[dep_id] = None   # send in flight: edit again afterwards
            await asyncio.sleep(0.05)
            return
        if not msgs:
            return  # still queued: it is rendered from the database when sent
        ccfg = self.cfg.chains.get(dep.chain)
        text = format_deployment(dep, ccfg, self.s("timezone", "UTC"))
        for chat_id, message_id in msgs:
            wait = self._take_token(chat_id)
            if wait > 0:
                await asyncio.sleep(wait)
            try:
                await self.bot.edit_message_text(text, chat_id=chat_id, message_id=message_id, parse_mode=ParseMode.HTML,
                                                 reply_markup=deployment_markup(dep, ccfg), disable_web_page_preview=True)
            except RetryAfter as e:
                self._edits[dep_id] = None
                await asyncio.sleep(_retry_seconds(e))
                return
            except BadRequest as e:
                if "not modified" not in str(e).lower():
                    log.debug("edit failed: %s", e)
            except (TimedOut, NetworkError, Forbidden) as e:
                log.debug("edit failed: %s", e)
