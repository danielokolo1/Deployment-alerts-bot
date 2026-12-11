"""Turns monitor events into Telegram messages.

* De-duplicates through the database (unique chain+address) and edits the original
  message when a deployment moves stage (PENDING -> IN BLOCK -> CONFIRMED / DROPPED)
  or when metadata arrives later.
* Rate-limited send queue: new alerts first, other notices next, edits last (coalesced).
* Watchlist: activity summaries for watched contracts, and "possible match" alerts when
  a new deployment has the same ticker/name as a watched token without an address.
* Launchpads: auto-switch Upcoming -> Live when a watched deployer/factory deploys.
"""
from __future__ import annotations

import asyncio
import collections
import logging
import time
from dataclasses import dataclass, field
from typing import Any, Optional

from telegram import Bot, CopyTextButton, InlineKeyboardButton, InlineKeyboardMarkup
from telegram.constants import ParseMode
from telegram.error import BadRequest, Forbidden, RetryAfter, TimedOut, NetworkError

from .config import Config
from .db import Database, norm_address
from .fmt import chain_label, esc, format_deployment, short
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
        self._alerted.update(await self.db.recently_alerted_ids(time.time() - 86400))
        await self.reload_watch()
        await self.reload_launchpads()

    async def reload_settings(self) -> None:
        self.settings = await self.db.get_settings()

    async def reload_watch(self) -> None:
        self._watch = await self.db.list_watch()
        m: dict[str, set[str]] = {}
        for w in self._watch:
            if w.get("address"):
                m.setdefault(w["chain"], set()).add(w["address"])
        self._watch_addr = m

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
        out = list(dict.fromkeys(self.cfg.admin_ids + self.cfg.alert_chat_ids))
        return out

    def s(self, key: str, default: str = "1") -> str:
        return self.settings.get(key, default)

    def on(self, key: str) -> bool:
        return self.s(key) == "1"

    # ------------------------------------------------------------ sink API
    def watched_addresses(self, chain: str) -> set[str]:
        return set(self._watch_addr.get(chain, set()))

    async def on_error(self, chain: str, message: str) -> None:
        key = (chain, message[:80])
        now = time.time()
        if now - self._last_err.get(key, 0) < 60:
            return
        self._last_err[key] = now
        await self.db.log_error(chain, message)

    def should_alert(self, dep: Deployment) -> bool:
        if not self.on("alerts_enabled"):
            return False
        if self.s(f"chain_{dep.chain}_alerts", "1") != "1":
            return False
        if dep.stage == Stage.DROPPED:
            return False
        if dep.stage == Stage.PENDING and not self.on("show_pending"):
            return False
        if self.on("tokens_only") and not dep.is_token:
            return False
        return True

    async def on_deployment(self, dep: Deployment) -> None:
        stored, is_new, stage_changed, meta_changed = await self.db.upsert_deployment(dep)
        if not (is_new or stage_changed or meta_changed):
            return
        if stored.id in self._alerted:
            if self.on("stage_updates"):
                self._edits[stored.id] = None
                self._edits.move_to_end(stored.id)
                self._wake.set()
        elif self.should_alert(stored):
            self._alerted.add(stored.id)
            await self.db.mark_alerted(stored.id)
            ccfg = self.cfg.chains.get(stored.chain)
            text = format_deployment(stored, ccfg, self.s("timezone", "UTC"))
            for chat in self.recipients:
                self._q_new.append(Outgoing(chat, text, deployment_markup(stored, ccfg), dep_id=stored.id))
            self._wake.set()
        if (is_new or meta_changed) and stored.stage != Stage.DROPPED:
            await self._check_watch_match(stored)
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
    async def _check_watch_match(self, dep: Deployment) -> None:
        if not (dep.symbol or dep.name):
            return
        sym = (dep.symbol or "").lstrip("$").strip().lower()
        name = (dep.name or "").strip().lower()
        for w in self._watch:
            if w["chain"] != dep.chain or w.get("address"):
                continue
            wsym = w["symbol"].lstrip("$").strip().lower()
            wname = w["name"].strip().lower()
            if not ((sym and sym == wsym) or (name and name == wname)):
                continue
            key = (w["id"], dep.id)
            if key in self._matched:
                continue
            self._matched.add(key)
            ccfg = self.cfg.chains.get(dep.chain)
            text = (f"🎯 <b>WATCHLIST MATCH</b> · {esc(chain_label(ccfg, dep.chain))}\n\n"
                    f"A new deployment matches your watched token <b>{esc(w['name'])}</b> (${esc(w['symbol'])}).\n"
                    f"<b>Status:</b> {esc(dep.stage.name)}\n"
                    f"<b>Name / Symbol:</b> {esc(dep.name or '?')} / ${esc(dep.symbol or '?')}\n"
                    f"<b>Address:</b> <code>{esc(dep.address)}</code>\n"
                    f"<b>Deployer:</b> <code>{esc(dep.deployer or '?')}</code>\n\n"
                    f"<i>Same ticker/name is not proof it's the real project. Check the deployer and links.</i>")
            kb = InlineKeyboardMarkup([
                [InlineKeyboardButton("✅ Track this contract", callback_data=f"wt:{w['id']}:{dep.id}")],
                [InlineKeyboardButton("🔍 Explorer", url=ccfg.explorer_address(dep.address)) if ccfg else
                 InlineKeyboardButton("OK", callback_data="noop"),
                 InlineKeyboardButton("📋 Copy address", copy_text=CopyTextButton(dep.address[:256]))],
            ])
            await self.notify(text, kb, priority=True)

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
            await self.notify(text, kb)
            await self.db.update_watch(w["id"], "last_activity_at", now)
            b.count, b.kinds, b.last_sent = 0, collections.Counter(), now

    # ------------------------------------------------------------- sending
    async def notify(self, text: str, markup: Optional[InlineKeyboardMarkup] = None, priority: bool = False) -> None:
        for chat in self.recipients:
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
