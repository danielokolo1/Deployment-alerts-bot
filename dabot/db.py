"""SQLite persistence (WAL mode). All access goes through this class."""
from __future__ import annotations

import asyncio
import time
from dataclasses import asdict, fields
from pathlib import Path
from typing import Any, Optional

import aiosqlite

from .models import Deployment, Stage

SCHEMA = """
CREATE TABLE IF NOT EXISTS deployments (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    chain TEXT NOT NULL,
    address TEXT NOT NULL,
    tx_hash TEXT NOT NULL,
    deployer TEXT,
    stage INTEGER NOT NULL,
    block_number INTEGER,
    block_hash TEXT,
    timestamp INTEGER,
    detected_at REAL NOT NULL,
    name TEXT,
    symbol TEXT,
    decimals INTEGER,
    total_supply TEXT,
    is_token INTEGER NOT NULL DEFAULT 0,
    source TEXT,
    factory TEXT,
    confirm_note TEXT,
    alerted INTEGER NOT NULL DEFAULT 0,
    UNIQUE(chain, address)
);
CREATE INDEX IF NOT EXISTS idx_dep_detected ON deployments(detected_at);
CREATE INDEX IF NOT EXISTS idx_dep_symbol ON deployments(chain, symbol);

CREATE TABLE IF NOT EXISTS alert_messages (
    deployment_id INTEGER NOT NULL,
    chat_id INTEGER NOT NULL,
    message_id INTEGER NOT NULL,
    PRIMARY KEY (deployment_id, chat_id)
);

CREATE TABLE IF NOT EXISTS watch_tokens (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    symbol TEXT NOT NULL,
    chain TEXT NOT NULL,
    address TEXT,
    created_at REAL NOT NULL,
    last_activity_at REAL
);

CREATE TABLE IF NOT EXISTS watch_hits (
    watch_id INTEGER NOT NULL,
    deployment_id INTEGER NOT NULL,
    user_id INTEGER,
    ts REAL NOT NULL,
    PRIMARY KEY (watch_id, deployment_id)
);

CREATE TABLE IF NOT EXISTS known_users (
    user_id INTEGER PRIMARY KEY,
    username TEXT,
    seen_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS launchpads (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    name TEXT NOT NULL,
    chain TEXT NOT NULL,
    website TEXT,
    twitter TEXT,
    launch_at INTEGER,
    status TEXT NOT NULL DEFAULT 'Upcoming',
    notes TEXT,
    watch_address TEXT,
    reminded_24h INTEGER NOT NULL DEFAULT 0,
    reminded_1h INTEGER NOT NULL DEFAULT 0,
    reminded_start INTEGER NOT NULL DEFAULT 0,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS errors (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,
    chain TEXT,
    message TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS chain_cursor (
    chain TEXT PRIMARY KEY,
    last_block INTEGER NOT NULL,
    updated_at REAL NOT NULL
);
"""

DEFAULT_SETTINGS = {
    "alerts_enabled": "1",       # master switch for watchlist deployment alerts
    "tokens_only": "1",          # only alert on contracts that look like tokens
    "show_pending": "1",         # send mempool (PENDING) alerts where available
    "stage_updates": "1",        # edit alerts as the stage changes
    "watch_throttle_sec": "60",  # min seconds between activity summaries per watched token
    "timezone": "UTC",
    "reminder_24h": "1",
    "reminder_1h": "1",
    "share_usernames": "",       # comma-separated @usernames (lowercase, no @) who may use the bot and get alerts
}

_DEP_FIELDS = [f.name for f in fields(Deployment) if f.name != "id"]
_TRANSITIONS = {
    # old stage -> stages it may move to
    Stage.PENDING: {Stage.INCLUDED, Stage.CONFIRMED, Stage.DROPPED},
    Stage.INCLUDED: {Stage.CONFIRMED, Stage.DROPPED},
    Stage.CONFIRMED: set(),
    Stage.DROPPED: {Stage.INCLUDED, Stage.CONFIRMED},
}


def norm_address(chain_type: str, addr: Optional[str]) -> Optional[str]:
    if addr is None:
        return None
    addr = addr.strip()
    return addr.lower() if chain_type == "evm" or addr.startswith("0x") else addr


class Database:
    def __init__(self, path: str):
        self.path = path
        self.conn: Optional[aiosqlite.Connection] = None
        self.lock = asyncio.Lock()

    async def open(self) -> None:
        if self.path != ":memory:":
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self.conn = await aiosqlite.connect(self.path)
        self.conn.row_factory = aiosqlite.Row
        await self.conn.execute("PRAGMA journal_mode=WAL")
        await self.conn.execute("PRAGMA synchronous=NORMAL")
        await self.conn.executescript(SCHEMA)
        cols = {r[1] for r in await self._all("PRAGMA table_info(watch_tokens)")}
        for col, typ in (("user_id", "INTEGER"), ("deployer", "TEXT")):
            if col not in cols:  # migrate databases created by older versions
                await self.conn.execute(f"ALTER TABLE watch_tokens ADD COLUMN {col} {typ}")
        for k, v in DEFAULT_SETTINGS.items():
            await self.conn.execute("INSERT OR IGNORE INTO settings(key, value) VALUES (?, ?)", (k, v))
        await self.conn.commit()

    async def close(self) -> None:
        if self.conn:
            await self.conn.close()

    # ------------------------------------------------------------------ helpers
    async def _one(self, sql: str, args: tuple = ()) -> Optional[aiosqlite.Row]:
        async with self.conn.execute(sql, args) as cur:
            return await cur.fetchone()

    async def _all(self, sql: str, args: tuple = ()) -> list[aiosqlite.Row]:
        async with self.conn.execute(sql, args) as cur:
            return list(await cur.fetchall())

    async def _exec(self, sql: str, args: tuple = ()) -> int:
        async with self.lock:
            cur = await self.conn.execute(sql, args)
            await self.conn.commit()
            return cur.lastrowid

    # -------------------------------------------------------------- deployments
    @staticmethod
    def row_to_deployment(r: aiosqlite.Row) -> Deployment:
        d = Deployment(**{k: r[k] for k in _DEP_FIELDS if k not in ("stage", "is_token")},
                       stage=Stage(r["stage"]), is_token=bool(r["is_token"]))
        d.id = r["id"]
        return d

    async def upsert_deployment(self, dep: Deployment) -> tuple[Deployment, bool, bool, bool]:
        """Insert or merge a deployment.

        Returns (stored, is_new, stage_changed, metadata_changed).
        Duplicates are merged on (chain, address), which is what prevents duplicate alerts.
        """
        async with self.lock:
            row = await self._one("SELECT * FROM deployments WHERE chain=? AND address=?", (dep.chain, dep.address))
            if row is None:
                vals = asdict(dep)
                vals.pop("id")
                vals["stage"] = int(dep.stage)
                vals["is_token"] = int(dep.is_token)
                cols = ",".join(vals)
                cur = await self.conn.execute(
                    f"INSERT INTO deployments({cols}) VALUES ({','.join('?' * len(vals))})", tuple(vals.values()))
                await self.conn.commit()
                dep.id = cur.lastrowid
                return dep, True, False, False
            old = self.row_to_deployment(row)
            merged = Deployment(**{k: getattr(old, k) for k in _DEP_FIELDS})
            merged.id = old.id
            stage_changed = dep.stage != old.stage and dep.stage in _TRANSITIONS[old.stage]
            if stage_changed:
                merged.stage = dep.stage
                for k in ("tx_hash", "deployer", "block_number", "block_hash", "timestamp", "confirm_note", "factory", "source"):
                    v = getattr(dep, k)
                    if v is not None:
                        setattr(merged, k, v)
            meta_changed = False
            for k in ("name", "symbol", "decimals", "total_supply"):
                v = getattr(dep, k)
                if v is not None and getattr(old, k) is None:
                    setattr(merged, k, v)
                    meta_changed = True
            if dep.is_token and not old.is_token:
                merged.is_token = True
                meta_changed = True
            for k in ("block_number", "block_hash", "timestamp", "deployer"):
                if getattr(merged, k) is None and getattr(dep, k) is not None:
                    setattr(merged, k, getattr(dep, k))
            if stage_changed or meta_changed:
                await self.conn.execute(
                    "UPDATE deployments SET tx_hash=?, deployer=?, stage=?, block_number=?, block_hash=?, timestamp=?, "
                    "name=?, symbol=?, decimals=?, total_supply=?, is_token=?, source=?, factory=?, confirm_note=? WHERE id=?",
                    (merged.tx_hash, merged.deployer, int(merged.stage), merged.block_number, merged.block_hash,
                     merged.timestamp, merged.name, merged.symbol, merged.decimals, merged.total_supply,
                     int(merged.is_token), merged.source, merged.factory, merged.confirm_note, merged.id))
                await self.conn.commit()
            return merged, False, stage_changed, meta_changed

    async def get_deployment(self, dep_id: int) -> Optional[Deployment]:
        r = await self._one("SELECT * FROM deployments WHERE id=?", (dep_id,))
        return self.row_to_deployment(r) if r else None

    async def recently_alerted_ids(self, since: float) -> list[int]:
        return [r[0] for r in await self._all("SELECT id FROM deployments WHERE alerted=1 AND detected_at>=?", (since,))]

    async def mark_alerted(self, dep_id: int) -> None:
        await self._exec("UPDATE deployments SET alerted=1 WHERE id=?", (dep_id,))

    async def recent_deployments(self, limit: int = 10, chain: Optional[str] = None, tokens_only: bool = False) -> list[Deployment]:
        sql = "SELECT * FROM deployments WHERE 1=1"
        args: list[Any] = []
        if chain:
            sql += " AND chain=?"
            args.append(chain)
        if tokens_only:
            sql += " AND is_token=1"
        sql += " ORDER BY detected_at DESC LIMIT ?"
        args.append(limit)
        return [self.row_to_deployment(r) for r in await self._all(sql, tuple(args))]

    async def count_deployments(self, since: Optional[float] = None, chain: Optional[str] = None) -> int:
        sql, args = "SELECT COUNT(*) FROM deployments WHERE 1=1", []
        if since:
            sql += " AND detected_at>=?"
            args.append(since)
        if chain:
            sql += " AND chain=?"
            args.append(chain)
        r = await self._one(sql, tuple(args))
        return r[0]

    async def find_deployments_by_symbol(self, chain: str, symbol: str, limit: int = 5) -> list[Deployment]:
        rows = await self._all("SELECT * FROM deployments WHERE chain=? AND symbol=? COLLATE NOCASE ORDER BY detected_at DESC LIMIT ?",
                               (chain, symbol, limit))
        return [self.row_to_deployment(r) for r in rows]

    async def prune_deployments(self, older_than_days: int = 30) -> None:
        cutoff = time.time() - older_than_days * 86400
        await self._exec("DELETE FROM alert_messages WHERE deployment_id IN (SELECT id FROM deployments WHERE detected_at<?)", (cutoff,))
        await self._exec("DELETE FROM deployments WHERE detected_at<?", (cutoff,))
        await self._exec("DELETE FROM errors WHERE ts<?", (cutoff,))

    # ----------------------------------------------------------- alert messages
    async def save_alert_message(self, dep_id: int, chat_id: int, message_id: int) -> None:
        await self._exec("INSERT OR REPLACE INTO alert_messages(deployment_id, chat_id, message_id) VALUES (?,?,?)",
                         (dep_id, chat_id, message_id))

    async def alert_messages(self, dep_id: int) -> list[tuple[int, int]]:
        rows = await self._all("SELECT chat_id, message_id FROM alert_messages WHERE deployment_id=?", (dep_id,))
        return [(r[0], r[1]) for r in rows]

    # --------------------------------------------------------------- watchlist
    async def add_watch(self, name: str, symbol: str, chain: str = "any", address: Optional[str] = None,
                        user_id: Optional[int] = None, deployer: Optional[str] = None) -> int:
        return await self._exec(
            "INSERT INTO watch_tokens(name, symbol, chain, address, created_at, user_id, deployer) VALUES (?,?,?,?,?,?,?)",
            (name, symbol, chain or "any", address, time.time(), user_id, deployer))

    async def list_watch(self, chain: Optional[str] = None, user_id: Optional[int] = None) -> list[dict]:
        sql, args = "SELECT * FROM watch_tokens WHERE 1=1", []
        if chain:
            sql += " AND chain=?"
            args.append(chain)
        if user_id is not None:
            sql += " AND (user_id=? OR user_id IS NULL)"
            args.append(user_id)
        sql += " ORDER BY id"
        return [dict(r) for r in await self._all(sql, tuple(args))]

    async def get_watch(self, wid: int) -> Optional[dict]:
        r = await self._one("SELECT * FROM watch_tokens WHERE id=?", (wid,))
        return dict(r) if r else None

    async def update_watch(self, wid: int, field: str, value: Any) -> None:
        assert field in {"name", "symbol", "chain", "address", "last_activity_at", "deployer"}
        await self._exec(f"UPDATE watch_tokens SET {field}=? WHERE id=?", (value, wid))

    async def delete_watch(self, wid: int) -> None:
        await self._exec("DELETE FROM watch_tokens WHERE id=?", (wid,))
        await self._exec("DELETE FROM watch_hits WHERE watch_id=?", (wid,))

    async def add_watch_hit(self, wid: int, dep_id: int, user_id: Optional[int]) -> bool:
        """Record a match. False if this deployment was already alerted for this watch entry."""
        async with self.lock:
            cur = await self.conn.execute(
                "INSERT OR IGNORE INTO watch_hits(watch_id, deployment_id, user_id, ts) VALUES (?,?,?,?)",
                (wid, dep_id, user_id, time.time()))
            await self.conn.commit()
            return cur.rowcount > 0

    async def watch_hit_stats(self) -> dict[int, tuple[int, float]]:
        rows = await self._all("SELECT watch_id, COUNT(*), MAX(ts) FROM watch_hits GROUP BY watch_id")
        return {r[0]: (r[1], r[2]) for r in rows}

    async def get_deployment_by_address(self, address: str) -> list[Deployment]:
        a = address.strip()
        rows = await self._all("SELECT * FROM deployments WHERE address=? OR address=?", (a, a.lower()))
        return [self.row_to_deployment(r) for r in rows]

    async def deployments_since(self, since: float) -> list[Deployment]:
        rows = await self._all("SELECT * FROM deployments WHERE detected_at>=? AND symbol IS NOT NULL", (since,))
        return [self.row_to_deployment(r) for r in rows]

    # ------------------------------------------------------------- known users
    async def remember_user(self, user_id: int, username: Optional[str]) -> None:
        await self._exec("INSERT OR REPLACE INTO known_users(user_id, username, seen_at) VALUES (?,?,?)",
                         (user_id, (username or "").lower() or None, time.time()))

    async def usernames(self) -> dict[int, str]:
        return {r[0]: r[1] for r in await self._all("SELECT user_id, username FROM known_users")}

    async def user_ids_for(self, usernames: list[str]) -> dict[str, int]:
        if not usernames:
            return {}
        q = ",".join("?" * len(usernames))
        rows = await self._all(f"SELECT username, user_id FROM known_users WHERE username IN ({q})", tuple(usernames))
        return {r[0]: r[1] for r in rows}

    # -------------------------------------------------------------- launchpads
    async def add_launchpad(self, data: dict) -> int:
        now = time.time()
        return await self._exec(
            "INSERT INTO launchpads(name, chain, website, twitter, launch_at, status, notes, watch_address, created_at, updated_at) "
            "VALUES (?,?,?,?,?,?,?,?,?,?)",
            (data["name"], data["chain"], data.get("website"), data.get("twitter"), data.get("launch_at"),
             data.get("status", "Upcoming"), data.get("notes"), data.get("watch_address"), now, now))

    async def list_launchpads(self, status: Optional[str] = None) -> list[dict]:
        if status:
            rows = await self._all("SELECT * FROM launchpads WHERE status=? ORDER BY launch_at IS NULL, launch_at", (status,))
        else:
            rows = await self._all("SELECT * FROM launchpads ORDER BY CASE status WHEN 'Live' THEN 0 WHEN 'Upcoming' THEN 1 ELSE 2 END, launch_at IS NULL, launch_at")
        return [dict(r) for r in rows]

    async def get_launchpad(self, lid: int) -> Optional[dict]:
        r = await self._one("SELECT * FROM launchpads WHERE id=?", (lid,))
        return dict(r) if r else None

    async def update_launchpad(self, lid: int, field: str, value: Any) -> None:
        allowed = {"name", "chain", "website", "twitter", "launch_at", "status", "notes", "watch_address",
                   "reminded_24h", "reminded_1h", "reminded_start"}
        assert field in allowed
        await self._exec(f"UPDATE launchpads SET {field}=?, updated_at=? WHERE id=?", (value, time.time(), lid))
        if field == "launch_at":  # new date -> reminders should fire again
            await self._exec("UPDATE launchpads SET reminded_24h=0, reminded_1h=0, reminded_start=0 WHERE id=?", (lid,))

    async def delete_launchpad(self, lid: int) -> None:
        await self._exec("DELETE FROM launchpads WHERE id=?", (lid,))

    async def count_launchpads(self, status: Optional[str] = None) -> int:
        if status:
            return (await self._one("SELECT COUNT(*) FROM launchpads WHERE status=?", (status,)))[0]
        return (await self._one("SELECT COUNT(*) FROM launchpads"))[0]

    # ---------------------------------------------------------------- settings
    async def clear_watch_deployer_locks(self) -> int:
        rows = await self._all("SELECT id FROM watch_tokens WHERE deployer IS NOT NULL AND deployer != ''")
        await self._exec("UPDATE watch_tokens SET deployer=NULL WHERE deployer IS NOT NULL")
        return len(rows)

    async def get_settings(self) -> dict[str, str]:
        return {r[0]: r[1] for r in await self._all("SELECT key, value FROM settings")}

    async def set_setting(self, key: str, value: str) -> None:
        await self._exec("INSERT OR REPLACE INTO settings(key, value) VALUES (?,?)", (key, str(value)))

    # ------------------------------------------------------------------ errors
    async def log_error(self, chain: Optional[str], message: str) -> None:
        await self._exec("INSERT INTO errors(ts, chain, message) VALUES (?,?,?)", (time.time(), chain, message[:500]))

    async def recent_errors(self, limit: int = 5) -> list[dict]:
        return [dict(r) for r in await self._all("SELECT * FROM errors ORDER BY ts DESC LIMIT ?", (limit,))]

    # ------------------------------------------------------------------ cursor
    async def get_cursor(self, chain: str) -> Optional[int]:
        r = await self._one("SELECT last_block FROM chain_cursor WHERE chain=?", (chain,))
        return r[0] if r else None

    async def set_cursor(self, chain: str, block: int) -> None:
        await self._exec("INSERT OR REPLACE INTO chain_cursor(chain, last_block, updated_at) VALUES (?,?,?)",
                         (chain, block, time.time()))
