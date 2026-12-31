"""XP, Leveling, Daily Claim, and Automatic Leaderboard System (Asia/Kolkata)."""

from __future__ import annotations

import asyncio
import calendar
import json
import logging
import math
import re
import sqlite3
import time
from dataclasses import dataclass
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Literal
from zoneinfo import ZoneInfo

import aiosqlite
import discord

logger = logging.getLogger("google_tts_bot.xp")

IST = ZoneInfo("Asia/Kolkata")
DAILY_XP_REWARD = 20
CHAT_XP_REWARD = 5
CHAT_XP_COOLDOWN_SECONDS = 20.0
DAILY_CLAIM_PHRASE = "tts daily"
LEADERBOARD_CHANNEL_NAME = "🏆・leaderboard"
_WHITESPACE_RE = re.compile(r"\s+")

PeriodType = Literal["weekly", "monthly", "alltime"]

RANK_TIERS: tuple[tuple[int, int | None, str, str, int], ...] = (
    (1, 5, "Bronze", "🥉", 0xCD7F32),
    (6, 10, "Silver", "🥈", 0xC0C0C0),
    (11, 20, "Gold", "🥇", 0xFFD700),
    (21, 30, "Platinum", "💠", 0x5BC0BE),
    (31, 40, "Diamond", "💎", 0x56B4E9),
    (41, 50, "Master", "👑", 0x9B59B6),
    (51, None, "Legend", "🌟", 0xE74C3C),
)


def utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def ist_now(reference: datetime | None = None) -> datetime:
    if reference is None:
        return datetime.now(IST)
    if reference.tzinfo is None:
        return reference.replace(tzinfo=timezone.utc).astimezone(IST)
    return reference.astimezone(IST)


def is_daily_claim_phrase(content: str) -> bool:
    """Return True if the message is the exact phrase 'tts daily' (case-insensitive)."""
    if not content:
        return False
    normalized = _WHITESPACE_RE.sub(" ", content.strip()).lower()
    return normalized == DAILY_CLAIM_PHRASE


def level_from_xp(total_xp: int) -> int:
    """Compute level from total XP where Required XP to pass level L is 100 * L^2."""
    xp = max(0, int(total_xp))
    return math.isqrt(xp // 100) + 1


def xp_for_level_start(level: int) -> int:
    """Total lifetime XP at which the given level begins."""
    lvl = max(1, int(level))
    return 100 * ((lvl - 1) ** 2)


def xp_required_for_next_level(level: int) -> int:
    """Total lifetime XP required to complete the given level (100 * Level^2)."""
    lvl = max(1, int(level))
    return 100 * (lvl ** 2)


def get_rank_info(level: int) -> tuple[str, str, int]:
    """Return (rank_name, rank_emoji, embed_color) for a level."""
    lvl = max(1, int(level))
    for min_lvl, max_lvl, name, emoji, color in RANK_TIERS:
        if lvl >= min_lvl and (max_lvl is None or lvl <= max_lvl):
            return name, emoji, color
    return "Legend", "🔥", 0xFF6D00


def get_week_bounds(target_date: date) -> tuple[date, date]:
    """Return (Monday, Sunday) bounds for the week containing target_date."""
    start = target_date - timedelta(days=target_date.weekday())
    end = start + timedelta(days=6)
    return start, end


def get_month_bounds(target_date: date) -> tuple[date, date]:
    """Return (first_day, last_day) bounds for the month containing target_date."""
    start = date(target_date.year, target_date.month, 1)
    last_day = calendar.monthrange(target_date.year, target_date.month)[1]
    end = date(target_date.year, target_date.month, last_day)
    return start, end


def build_progress_bar(current: int, total: int, length: int = 12) -> str:
    """Render a clean Unicode progress bar."""
    if total <= 0:
        return "█" * length
    ratio = max(0.0, min(1.0, current / total))
    filled = int(round(ratio * length))
    return ("█" * filled) + ("░" * (length - filled))


def next_daily_reset_timestamp(reference: datetime | None = None) -> int:
    """Return Unix timestamp of the next 00:00 Asia/Kolkata reset."""
    now = ist_now(reference)
    next_midnight = datetime(
        now.year, now.month, now.day, 0, 0, 0, tzinfo=IST
    ) + timedelta(days=1)
    return int(next_midnight.timestamp())


@dataclass(frozen=True, slots=True)
class ClaimResult:
    awarded: bool
    already_claimed: bool
    claim_date: str
    xp_awarded: int
    total_xp: int
    old_level: int
    new_level: int
    leveled_up: bool
    rank_name: str
    rank_emoji: str


@dataclass(frozen=True, slots=True)
class LeaderboardEntry:
    position: int
    discord_id: int
    xp: int
    total_xp: int
    level: int
    rank_name: str
    rank_emoji: str


@dataclass(frozen=True, slots=True)
class UserProfile:
    discord_id: int
    total_xp: int
    level: int
    rank_name: str
    rank_emoji: str
    rank_color: int
    weekly_xp: int
    monthly_xp: int
    weekly_pos: int | None
    monthly_pos: int | None
    alltime_pos: int | None
    total_claims: int
    claimed_today: bool
    last_claim_date: str | None
    created_at: str | None


@dataclass(slots=True, frozen=True)
class AutoMessageRule:
    guild_id: int
    trigger_text: str
    response_text: str
    send_dm: bool
    send_chat: bool


class XPDatabase:
    """Async SQLite persistence for daily claims, atomic XP updates, and leaderboard periods."""

    def __init__(self, db_path: Path) -> None:
        self._db_path = db_path
        self._conn: aiosqlite.Connection | None = None
        self._lock = asyncio.Lock()
        self._duplicate_reply_cooldowns: dict[int, float] = {}
        self._chat_xp_cooldowns: dict[tuple[int, int], float] = {}
        self._auto_msg_cooldowns: dict[tuple[int, int, str], float] = {}
        self._lb_refresh_timestamps: dict[int, float] = {}
        self._last_rollover_date: str | None = None
        self._welcomed_cache: set[tuple[int, int]] = set()
        self._auto_messages_cache: dict[int, list[AutoMessageRule]] = {}

    async def initialize(self) -> None:
        """Open DB, enable WAL & constraints, and create/migrate tables."""
        self._db_path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = await aiosqlite.connect(self._db_path)
        self._conn.row_factory = aiosqlite.Row
        await self._conn.execute("PRAGMA journal_mode=WAL;")
        await self._conn.execute("PRAGMA foreign_keys=ON;")
        await self._conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS users (
                discord_id INTEGER PRIMARY KEY,
                total_xp INTEGER NOT NULL DEFAULT 0,
                level INTEGER NOT NULL DEFAULT 1,
                created_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS guild_users (
                guild_id INTEGER NOT NULL,
                discord_id INTEGER NOT NULL,
                total_xp INTEGER NOT NULL DEFAULT 0,
                level INTEGER NOT NULL DEFAULT 1,
                created_at TEXT NOT NULL,
                PRIMARY KEY (guild_id, discord_id)
            );

            CREATE TABLE IF NOT EXISTS daily_claims (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                discord_id INTEGER NOT NULL,
                claim_date TEXT NOT NULL,
                xp_awarded INTEGER NOT NULL CHECK (xp_awarded = 20),
                guild_id INTEGER,
                claimed_at TEXT NOT NULL,
                UNIQUE(discord_id, claim_date),
                FOREIGN KEY (discord_id) REFERENCES users(discord_id)
            );

            CREATE TABLE IF NOT EXISTS xp_transactions (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                discord_id INTEGER NOT NULL,
                xp_amount INTEGER NOT NULL,
                source TEXT NOT NULL,
                guild_id INTEGER,
                xp_date TEXT,
                created_at TEXT NOT NULL,
                FOREIGN KEY (discord_id) REFERENCES users(discord_id)
            );

            CREATE TABLE IF NOT EXISTS leaderboard_periods (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                period_type TEXT NOT NULL CHECK (period_type IN ('weekly', 'monthly')),
                start_date TEXT NOT NULL,
                end_date TEXT NOT NULL,
                archived_at TEXT,
                snapshot_json TEXT,
                UNIQUE(period_type, start_date)
            );

            CREATE TABLE IF NOT EXISTS leaderboard_messages (
                guild_id INTEGER PRIMARY KEY,
                channel_id INTEGER NOT NULL,
                message_id INTEGER NOT NULL,
                updated_at TEXT NOT NULL
            );

            CREATE TABLE IF NOT EXISTS welcomed_users (
                guild_id INTEGER NOT NULL,
                discord_id INTEGER NOT NULL,
                welcomed_at TEXT NOT NULL,
                PRIMARY KEY (guild_id, discord_id)
            );

            CREATE TABLE IF NOT EXISTS custom_welcome_messages (
                guild_id INTEGER NOT NULL,
                discord_id INTEGER NOT NULL,
                message TEXT NOT NULL,
                set_by INTEGER NOT NULL,
                updated_at TEXT NOT NULL,
                PRIMARY KEY (guild_id, discord_id)
            );

            CREATE TABLE IF NOT EXISTS welcome_whitelist (
                guild_id INTEGER NOT NULL,
                discord_id INTEGER NOT NULL,
                added_by INTEGER NOT NULL,
                added_at TEXT NOT NULL,
                PRIMARY KEY (guild_id, discord_id)
            );

            CREATE TABLE IF NOT EXISTS auto_messages (
                guild_id INTEGER NOT NULL,
                trigger_text TEXT NOT NULL,
                response_text TEXT NOT NULL,
                send_dm INTEGER NOT NULL DEFAULT 1,
                send_chat INTEGER NOT NULL DEFAULT 1,
                created_by INTEGER NOT NULL,
                updated_at TEXT NOT NULL,
                PRIMARY KEY (guild_id, trigger_text)
            );

            CREATE INDEX IF NOT EXISTS idx_daily_claims_date ON daily_claims(claim_date);
            CREATE INDEX IF NOT EXISTS idx_daily_claims_user_date ON daily_claims(discord_id, claim_date);
            CREATE INDEX IF NOT EXISTS idx_xp_tx_user ON xp_transactions(discord_id);
            """
        )
        # Safe migration for existing databases lacking xp_date on xp_transactions.
        cols_cur = await self._conn.execute("PRAGMA table_info(xp_transactions)")
        col_names = {str(r["name"]) for r in await cols_cur.fetchall()}
        if "xp_date" not in col_names:
            await self._conn.execute("ALTER TABLE xp_transactions ADD COLUMN xp_date TEXT")
            await self._conn.execute(
                "UPDATE xp_transactions SET xp_date = substr(created_at, 1, 10) WHERE xp_date IS NULL"
            )
        await self._conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_xp_tx_date ON xp_transactions(xp_date)"
        )
        await self._conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_xp_tx_guild_date ON xp_transactions(guild_id, xp_date)"
        )
        # Backfill per-guild XP table from existing transactions if empty (zero data loss).
        gu_cnt_cur = await self._conn.execute("SELECT COUNT(*) AS cnt FROM guild_users")
        if int((await gu_cnt_cur.fetchone())["cnt"]) == 0:
            tx_cur = await self._conn.execute(
                """
                SELECT guild_id, discord_id, SUM(xp_amount) AS total_xp, MIN(created_at) AS created_at
                FROM xp_transactions
                WHERE guild_id IS NOT NULL
                GROUP BY guild_id, discord_id
                """
            )
            for row in await tx_cur.fetchall():
                tot = int(row["total_xp"] or 0)
                await self._conn.execute(
                    """
                    INSERT OR IGNORE INTO guild_users (guild_id, discord_id, total_xp, level, created_at)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    (int(row["guild_id"]), int(row["discord_id"]), tot, level_from_xp(tot), str(row["created_at"])),
                )
        await self._conn.commit()
        cur = await self._conn.execute("SELECT guild_id, discord_id FROM welcomed_users")
        self._welcomed_cache = {(int(r["guild_id"]), int(r["discord_id"])) for r in await cur.fetchall()}
        am_cur = await self._conn.execute(
            "SELECT guild_id, trigger_text, response_text, send_dm, send_chat FROM auto_messages ORDER BY trigger_text ASC"
        )
        self._auto_messages_cache = {}
        for r in await am_cur.fetchall():
            rule = AutoMessageRule(
                guild_id=int(r["guild_id"]),
                trigger_text=str(r["trigger_text"]),
                response_text=str(r["response_text"]),
                send_dm=bool(r["send_dm"]),
                send_chat=bool(r["send_chat"]),
            )
            self._auto_messages_cache.setdefault(rule.guild_id, []).append(rule)
        await self.rollover_periods_if_needed()
        logger.info("XP database initialized at %s", self._db_path)

    async def close(self) -> None:
        if self._conn is not None:
            await self._conn.close()
            self._conn = None

    def _require_conn(self) -> aiosqlite.Connection:
        if self._conn is None:
            raise RuntimeError("XPDatabase.initialize() must be called before use.")
        return self._conn

    def is_user_welcomed(self, guild_id: int, discord_id: int) -> bool:
        """Fast in-memory check whether the user has already received the first-message guide."""
        return (guild_id, discord_id) in self._welcomed_cache

    async def register_first_message_user(
        self,
        guild_id: int,
        discord_id: int,
    ) -> tuple[bool, int]:
        """Atomically record a user's first message in a guild (awards 0 XP).

        Returns:
            (is_first_message, current_level)
        """
        key = (guild_id, discord_id)
        if key in self._welcomed_cache:
            return False, 1

        conn = self._require_conn()
        now_iso = utc_now_iso()
        async with self._lock:
            cursor = await conn.execute(
                """
                INSERT OR IGNORE INTO welcomed_users (guild_id, discord_id, welcomed_at)
                VALUES (?, ?, ?)
                """,
                (guild_id, discord_id, now_iso),
            )
            inserted = cursor.rowcount > 0
            await conn.execute(
                """
                INSERT OR IGNORE INTO users (discord_id, total_xp, level, created_at)
                VALUES (?, 0, 1, ?)
                """,
                (discord_id, now_iso),
            )
            await conn.execute(
                """
                INSERT OR IGNORE INTO guild_users (guild_id, discord_id, total_xp, level, created_at)
                VALUES (?, ?, 0, 1, ?)
                """,
                (guild_id, discord_id, now_iso),
            )
            cur = await conn.execute(
                "SELECT level FROM guild_users WHERE guild_id = ? AND discord_id = ?",
                (guild_id, discord_id),
            )
            row = await cur.fetchone()
            level = int(row["level"]) if row else 1
            await conn.commit()

        self._welcomed_cache.add(key)
        return inserted, level

    def should_notify_duplicate(self, user_id: int, cooldown_seconds: float = 10.0) -> bool:
        """Throttle repeated 'already claimed' notices to prevent spam floods."""
        now = time.monotonic()
        last = self._duplicate_reply_cooldowns.get(user_id)
        if last is not None and (now - last) < cooldown_seconds:
            return False
        self._duplicate_reply_cooldowns[user_id] = now
        return True

    async def rollover_periods_if_needed(self, now: datetime | None = None) -> int:
        """Archive ended weekly/monthly periods and ensure current period rows exist."""
        conn = self._require_conn()
        current_ist = ist_now(now)
        today = current_ist.date()
        today_str = today.isoformat()
        # Fast path: skip write transaction if we already verified periods for today (live clock).
        if now is None and self._last_rollover_date == today_str:
            return 0
        week_start, week_end = get_week_bounds(today)
        month_start, month_end = get_month_bounds(today)
        archived_count = 0

        async with self._lock:
            await conn.execute("BEGIN IMMEDIATE;")
            try:
                cursor = await conn.execute(
                    """
                    SELECT id, period_type, start_date, end_date
                    FROM leaderboard_periods
                    WHERE archived_at IS NULL AND end_date < ?
                    ORDER BY start_date ASC
                    """,
                    (today.isoformat(),),
                )
                expired = await cursor.fetchall()
                for row in expired:
                    snap_cursor = await conn.execute(
                        """
                        SELECT xt.discord_id, SUM(xt.xp_amount) AS period_xp,
                               u.total_xp, u.level
                        FROM xp_transactions xt
                        JOIN users u ON u.discord_id = xt.discord_id
                        WHERE xt.xp_date >= ? AND xt.xp_date <= ?
                        GROUP BY xt.discord_id
                        ORDER BY period_xp DESC, u.total_xp DESC, xt.discord_id ASC
                        LIMIT 50
                        """,
                        (row["start_date"], row["end_date"]),
                    )
                    snap_rows = [
                        {
                            "discord_id": int(r["discord_id"]),
                            "period_xp": int(r["period_xp"]),
                            "total_xp": int(r["total_xp"]),
                            "level": int(r["level"]),
                        }
                        for r in await snap_cursor.fetchall()
                    ]
                    await conn.execute(
                        """
                        UPDATE leaderboard_periods
                        SET archived_at = ?, snapshot_json = ?
                        WHERE id = ?
                        """,
                        (utc_now_iso(), json.dumps(snap_rows), int(row["id"])),
                    )
                    archived_count += 1

                for p_type, p_start, p_end in (
                    ("weekly", week_start.isoformat(), week_end.isoformat()),
                    ("monthly", month_start.isoformat(), month_end.isoformat()),
                ):
                    await conn.execute(
                        """
                        INSERT OR IGNORE INTO leaderboard_periods (
                            period_type, start_date, end_date
                        ) VALUES (?, ?, ?)
                        """,
                        (p_type, p_start, p_end),
                    )

                await conn.commit()
                if now is None:
                    self._last_rollover_date = today_str
            except Exception:
                await conn.execute("ROLLBACK;")
                raise

        if archived_count:
            logger.info("Archived %d completed leaderboard period(s).", archived_count)
        return archived_count

    async def claim_daily_xp(
        self,
        discord_id: int,
        guild_id: int | None = None,
        *,
        now: datetime | None = None,
    ) -> ClaimResult:
        """Atomically award exactly 20 XP once per user per Asia/Kolkata day."""
        await self.rollover_periods_if_needed(now=now)
        conn = self._require_conn()
        current_ist = ist_now(now)
        claim_date = current_ist.date().isoformat()
        now_iso = utc_now_iso()

        async with self._lock:
            await conn.execute("BEGIN IMMEDIATE;")
            try:
                # Ensure user record exists.
                await conn.execute(
                    """
                    INSERT OR IGNORE INTO users (discord_id, total_xp, level, created_at)
                    VALUES (?, 0, 1, ?)
                    """,
                    (discord_id, now_iso),
                )

                cur = await conn.execute(
                    "SELECT total_xp, level FROM users WHERE discord_id = ?",
                    (discord_id,),
                )
                user_row = await cur.fetchone()
                old_xp = int(user_row["total_xp"])
                old_level = int(user_row["level"])

                try:
                    await conn.execute(
                        """
                        INSERT INTO daily_claims (
                            discord_id, claim_date, xp_awarded, guild_id, claimed_at
                        ) VALUES (?, ?, ?, ?, ?)
                        """,
                        (discord_id, claim_date, DAILY_XP_REWARD, guild_id, now_iso),
                    )
                except sqlite3.IntegrityError:
                    await conn.execute("ROLLBACK;")
                    rank_name, rank_emoji, _ = get_rank_info(old_level)
                    return ClaimResult(
                        awarded=False,
                        already_claimed=True,
                        claim_date=claim_date,
                        xp_awarded=0,
                        total_xp=old_xp,
                        old_level=old_level,
                        new_level=old_level,
                        leveled_up=False,
                        rank_name=rank_name,
                        rank_emoji=rank_emoji,
                    )

                new_xp = old_xp + DAILY_XP_REWARD
                new_level = level_from_xp(new_xp)
                await conn.execute(
                    "UPDATE users SET total_xp = ?, level = ? WHERE discord_id = ?",
                    (new_xp, new_level, discord_id),
                )
                await conn.execute(
                    """
                    INSERT INTO xp_transactions (
                        discord_id, xp_amount, source, guild_id, xp_date, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (discord_id, DAILY_XP_REWARD, "tts_daily", guild_id, claim_date, now_iso),
                )
                await conn.commit()

                rank_name, rank_emoji, _ = get_rank_info(new_level)
                return ClaimResult(
                    awarded=True,
                    already_claimed=False,
                    claim_date=claim_date,
                    xp_awarded=DAILY_XP_REWARD,
                    total_xp=new_xp,
                    old_level=old_level,
                    new_level=new_level,
                    leveled_up=new_level > old_level,
                    rank_name=rank_name,
                    rank_emoji=rank_emoji,
                )
            except Exception:
                try:
                    await conn.execute("ROLLBACK;")
                except Exception:
                    pass
                raise

    async def get_custom_welcome(self, guild_id: int, discord_id: int) -> str | None:
        conn = self._require_conn()
        cur = await conn.execute(
            "SELECT message FROM custom_welcome_messages WHERE guild_id = ? AND discord_id = ?;",
            (guild_id, discord_id),
        )
        row = await cur.fetchone()
        return str(row["message"]) if row else None

    async def set_custom_welcome(
        self, guild_id: int, discord_id: int, message: str, set_by: int
    ) -> None:
        conn = self._require_conn()
        now_iso = datetime.now(IST).isoformat()
        await conn.execute(
            """
            INSERT INTO custom_welcome_messages (guild_id, discord_id, message, set_by, updated_at)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(guild_id, discord_id) DO UPDATE SET
                message = excluded.message,
                set_by = excluded.set_by,
                updated_at = excluded.updated_at;
            """,
            (guild_id, discord_id, message, set_by, now_iso),
        )
        await conn.commit()

    async def remove_custom_welcome(self, guild_id: int, discord_id: int) -> bool:
        conn = self._require_conn()
        cur = await conn.execute(
            "DELETE FROM custom_welcome_messages WHERE guild_id = ? AND discord_id = ?;",
            (guild_id, discord_id),
        )
        await conn.commit()
        return cur.rowcount > 0

    async def is_welcome_whitelisted(
        self, guild_id: int, discord_id: int, owner_ids: frozenset[int] | set[int] = frozenset()
    ) -> bool:
        if discord_id in owner_ids:
            return True
        conn = self._require_conn()
        cur = await conn.execute(
            "SELECT 1 FROM welcome_whitelist WHERE guild_id = ? AND discord_id = ?;",
            (guild_id, discord_id),
        )
        return (await cur.fetchone()) is not None

    async def add_welcome_whitelist(self, guild_id: int, discord_id: int, added_by: int) -> None:
        conn = self._require_conn()
        await conn.execute(
            """
            INSERT OR IGNORE INTO welcome_whitelist (guild_id, discord_id, added_by, added_at)
            VALUES (?, ?, ?, ?);
            """,
            (guild_id, discord_id, added_by, datetime.now(IST).isoformat()),
        )
        await conn.commit()

    async def remove_welcome_whitelist(self, guild_id: int, discord_id: int) -> bool:
        conn = self._require_conn()
        cur = await conn.execute(
            "DELETE FROM welcome_whitelist WHERE guild_id = ? AND discord_id = ?;",
            (guild_id, discord_id),
        )
        await conn.commit()
        return cur.rowcount > 0

    def get_cached_auto_messages(self, guild_id: int) -> list[AutoMessageRule]:
        return list(self._auto_messages_cache.get(guild_id, ()))

    def can_trigger_auto_message(
        self, guild_id: int, discord_id: int, trigger_text: str, cooldown_seconds: float = 15.0
    ) -> bool:
        key = (guild_id, discord_id, trigger_text)
        now = time.monotonic()
        last = self._auto_msg_cooldowns.get(key)
        if last is not None and (now - last) < cooldown_seconds:
            return False
        self._auto_msg_cooldowns[key] = now
        return True

    async def set_auto_message(
        self,
        guild_id: int,
        trigger_text: str,
        response_text: str,
        *,
        send_dm: bool = True,
        send_chat: bool = True,
        created_by: int = 0,
    ) -> AutoMessageRule:
        conn = self._require_conn()
        norm_trigger = " ".join(trigger_text.strip().lower().split())
        now_iso = datetime.now(IST).isoformat()
        await conn.execute(
            """
            INSERT INTO auto_messages (guild_id, trigger_text, response_text, send_dm, send_chat, created_by, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(guild_id, trigger_text) DO UPDATE SET
                response_text = excluded.response_text,
                send_dm = excluded.send_dm,
                send_chat = excluded.send_chat,
                created_by = excluded.created_by,
                updated_at = excluded.updated_at;
            """,
            (guild_id, norm_trigger, response_text, int(send_dm), int(send_chat), created_by, now_iso),
        )
        await conn.commit()
        rule = AutoMessageRule(
            guild_id=guild_id,
            trigger_text=norm_trigger,
            response_text=response_text,
            send_dm=send_dm,
            send_chat=send_chat,
        )
        rules = [r for r in self._auto_messages_cache.get(guild_id, []) if r.trigger_text != norm_trigger]
        rules.append(rule)
        rules.sort(key=lambda r: r.trigger_text)
        self._auto_messages_cache[guild_id] = rules
        return rule

    async def remove_auto_message(self, guild_id: int, trigger_text: str) -> bool:
        conn = self._require_conn()
        norm_trigger = " ".join(trigger_text.strip().lower().split())
        cur = await conn.execute(
            "DELETE FROM auto_messages WHERE guild_id = ? AND trigger_text = ?;",
            (guild_id, norm_trigger),
        )
        await conn.commit()
        if cur.rowcount > 0:
            self._auto_messages_cache[guild_id] = [
                r for r in self._auto_messages_cache.get(guild_id, []) if r.trigger_text != norm_trigger
            ]
            return True
        return False

    async def list_welcome_whitelist(self, guild_id: int) -> list[int]:
        conn = self._require_conn()
        cur = await conn.execute(
            "SELECT discord_id FROM welcome_whitelist WHERE guild_id = ? ORDER BY added_at ASC;",
            (guild_id,),
        )
        return [int(r["discord_id"]) for r in await cur.fetchall()]

    def should_refresh_leaderboard(self, guild_id: int, min_interval: float = 5.0) -> bool:
        """Throttle live leaderboard edits during active chat bursts."""
        now = time.monotonic()
        last = self._lb_refresh_timestamps.get(guild_id)
        if last is not None and (now - last) < min_interval:
            return False
        self._lb_refresh_timestamps[guild_id] = now
        return True

    async def award_message_xp(
        self,
        discord_id: int,
        guild_id: int,
        *,
        xp_amount: int = CHAT_XP_REWARD,
        cooldown_seconds: float = CHAT_XP_COOLDOWN_SECONDS,
        now: datetime | None = None,
    ) -> ClaimResult:
        """Award automatic XP for a chat message (subject to per-user anti-spam cooldown)."""
        key = (guild_id, discord_id)
        mono_now = time.monotonic()
        last = self._chat_xp_cooldowns.get(key)
        if cooldown_seconds > 0 and last is not None and (mono_now - last) < cooldown_seconds:
            return ClaimResult(
                awarded=False,
                already_claimed=False,
                claim_date=ist_now(now).date().isoformat(),
                xp_awarded=0,
                total_xp=0,
                old_level=1,
                new_level=1,
                leveled_up=False,
                rank_name="Bronze",
                rank_emoji="🥉",
            )

        await self.rollover_periods_if_needed(now=now)
        conn = self._require_conn()
        xp_date = ist_now(now).date().isoformat()
        now_iso = utc_now_iso()

        async with self._lock:
            await conn.execute("BEGIN IMMEDIATE;")
            try:
                await conn.execute(
                    """
                    INSERT OR IGNORE INTO users (discord_id, total_xp, level, created_at)
                    VALUES (?, 0, 1, ?)
                    """,
                    (discord_id, now_iso),
                )
                await conn.execute(
                    """
                    INSERT OR IGNORE INTO guild_users (guild_id, discord_id, total_xp, level, created_at)
                    VALUES (?, ?, 0, 1, ?)
                    """,
                    (guild_id, discord_id, now_iso),
                )
                cur = await conn.execute(
                    "SELECT total_xp, level FROM guild_users WHERE guild_id = ? AND discord_id = ?",
                    (guild_id, discord_id),
                )
                row = await cur.fetchone()
                old_xp = int(row["total_xp"])
                old_level = int(row["level"])
                new_xp = old_xp + xp_amount
                new_level = level_from_xp(new_xp)

                await conn.execute(
                    "UPDATE guild_users SET total_xp = ?, level = ? WHERE guild_id = ? AND discord_id = ?",
                    (new_xp, new_level, guild_id, discord_id),
                )
                await conn.execute(
                    "UPDATE users SET total_xp = total_xp + ?, level = ? WHERE discord_id = ?",
                    (xp_amount, new_level, discord_id),
                )
                await conn.execute(
                    """
                    INSERT INTO xp_transactions (
                        discord_id, xp_amount, source, guild_id, xp_date, created_at
                    ) VALUES (?, ?, ?, ?, ?, ?)
                    """,
                    (discord_id, xp_amount, "chat_message", guild_id, xp_date, now_iso),
                )
                await conn.commit()
            except Exception:
                try:
                    await conn.execute("ROLLBACK;")
                except Exception:
                    pass
                raise

        self._chat_xp_cooldowns[key] = mono_now
        rank_name, rank_emoji, _ = get_rank_info(new_level)
        return ClaimResult(
            awarded=True,
            already_claimed=False,
            claim_date=xp_date,
            xp_awarded=xp_amount,
            total_xp=new_xp,
            old_level=old_level,
            new_level=new_level,
            leveled_up=new_level > old_level,
            rank_name=rank_name,
            rank_emoji=rank_emoji,
        )

    async def get_leaderboard(
        self,
        period: PeriodType,
        *,
        guild_id: int = 0,
        limit: int = 10,
        now: datetime | None = None,
    ) -> list[LeaderboardEntry]:
        """Fetch Top N entries for weekly, monthly, or all-time rankings."""
        await self.rollover_periods_if_needed(now=now)
        conn = self._require_conn()
        today = ist_now(now).date()

        async with self._lock:
            if period == "alltime":
                if guild_id > 0:
                    cursor = await conn.execute(
                        """
                        SELECT discord_id, total_xp AS xp, total_xp, level
                        FROM guild_users
                        WHERE guild_id = ? AND total_xp > 0
                        ORDER BY total_xp DESC, discord_id ASC
                        LIMIT ?
                        """,
                        (guild_id, limit),
                    )
                else:
                    cursor = await conn.execute(
                        """
                        SELECT discord_id, total_xp AS xp, total_xp, level
                        FROM users
                        WHERE total_xp > 0
                        ORDER BY total_xp DESC, discord_id ASC
                        LIMIT ?
                        """,
                        (limit,),
                    )
            else:
                if period == "weekly":
                    start, end = get_week_bounds(today)
                else:
                    start, end = get_month_bounds(today)
                if guild_id > 0:
                    cursor = await conn.execute(
                        """
                        SELECT xt.discord_id, SUM(xt.xp_amount) AS xp, gu.total_xp, gu.level
                        FROM xp_transactions xt
                        JOIN guild_users gu ON gu.guild_id = xt.guild_id AND gu.discord_id = xt.discord_id
                        WHERE xt.guild_id = ? AND xt.xp_date >= ? AND xt.xp_date <= ?
                        GROUP BY xt.discord_id
                        ORDER BY xp DESC, gu.total_xp DESC, xt.discord_id ASC
                        LIMIT ?
                        """,
                        (guild_id, start.isoformat(), end.isoformat(), limit),
                    )
                else:
                    cursor = await conn.execute(
                        """
                        SELECT xt.discord_id, SUM(xt.xp_amount) AS xp, u.total_xp, u.level
                        FROM xp_transactions xt
                        JOIN users u ON u.discord_id = xt.discord_id
                        WHERE xt.xp_date >= ? AND xt.xp_date <= ?
                        GROUP BY xt.discord_id
                        ORDER BY xp DESC, u.total_xp DESC, xt.discord_id ASC
                        LIMIT ?
                        """,
                        (start.isoformat(), end.isoformat(), limit),
                    )
            rows = await cursor.fetchall()

        entries: list[LeaderboardEntry] = []
        for idx, row in enumerate(rows, start=1):
            lvl = int(row["level"])
            rank_name, rank_emoji, _ = get_rank_info(lvl)
            entries.append(
                LeaderboardEntry(
                    position=idx,
                    discord_id=int(row["discord_id"]),
                    xp=int(row["xp"]),
                    total_xp=int(row["total_xp"]),
                    level=lvl,
                    rank_name=rank_name,
                    rank_emoji=rank_emoji,
                )
            )
        return entries

    async def get_archived_periods(self, period_type: Literal["weekly", "monthly"]) -> list[dict]:
        """Return archived period snapshots (useful for verification/history)."""
        conn = self._require_conn()
        async with self._lock:
            cursor = await conn.execute(
                """
                SELECT period_type, start_date, end_date, archived_at, snapshot_json
                FROM leaderboard_periods
                WHERE period_type = ? AND archived_at IS NOT NULL
                ORDER BY start_date DESC
                """,
                (period_type,),
            )
            rows = await cursor.fetchall()
            return [
                {
                    "period_type": str(r["period_type"]),
                    "start_date": str(r["start_date"]),
                    "end_date": str(r["end_date"]),
                    "archived_at": str(r["archived_at"]),
                    "snapshot": json.loads(r["snapshot_json"] or "[]"),
                }
                for r in rows
            ]

    async def get_user_profile(
        self,
        discord_id: int,
        *,
        guild_id: int = 0,
        now: datetime | None = None,
    ) -> UserProfile:
        """Return full XP, level, rank, period totals, positions, and claim stats."""
        await self.rollover_periods_if_needed(now=now)
        conn = self._require_conn()
        today = ist_now(now).date()
        today_str = today.isoformat()
        week_start, week_end = get_week_bounds(today)
        month_start, month_end = get_month_bounds(today)

        async with self._lock:
            if guild_id > 0:
                cur = await conn.execute(
                    "SELECT total_xp, level, created_at FROM guild_users WHERE guild_id = ? AND discord_id = ?",
                    (guild_id, discord_id),
                )
            else:
                cur = await conn.execute(
                    "SELECT total_xp, level, created_at FROM users WHERE discord_id = ?",
                    (discord_id,),
                )
            user_row = await cur.fetchone()
            total_xp = int(user_row["total_xp"]) if user_row else 0
            level = int(user_row["level"]) if user_row else 1
            created_at = str(user_row["created_at"]) if user_row else None

            cur = await conn.execute(
                """
                SELECT COUNT(*) AS cnt, MAX(claim_date) AS last_date
                FROM daily_claims WHERE discord_id = ?
                """,
                (discord_id,),
            )
            claim_stats = await cur.fetchone()
            total_claims = int(claim_stats["cnt"]) if claim_stats else 0
            last_claim_date = str(claim_stats["last_date"]) if claim_stats and claim_stats["last_date"] else None

            cur = await conn.execute(
                "SELECT 1 FROM daily_claims WHERE discord_id = ? AND claim_date = ?",
                (discord_id, today_str),
            )
            claimed_today = (await cur.fetchone()) is not None

            if guild_id > 0:
                cur = await conn.execute(
                    """
                    SELECT COALESCE(SUM(xp_amount), 0) AS xp
                    FROM xp_transactions
                    WHERE guild_id = ? AND discord_id = ? AND xp_date >= ? AND xp_date <= ?
                    """,
                    (guild_id, discord_id, week_start.isoformat(), week_end.isoformat()),
                )
                weekly_xp = int((await cur.fetchone())["xp"])

                cur = await conn.execute(
                    """
                    SELECT COALESCE(SUM(xp_amount), 0) AS xp
                    FROM xp_transactions
                    WHERE guild_id = ? AND discord_id = ? AND xp_date >= ? AND xp_date <= ?
                    """,
                    (guild_id, discord_id, month_start.isoformat(), month_end.isoformat()),
                )
                monthly_xp = int((await cur.fetchone())["xp"])

                alltime_pos: int | None = None
                if total_xp > 0:
                    cur = await conn.execute(
                        """
                        SELECT COUNT(*) + 1 AS pos FROM guild_users
                        WHERE guild_id = ? AND (total_xp > ? OR (total_xp = ? AND discord_id < ?))
                        """,
                        (guild_id, total_xp, total_xp, discord_id),
                    )
                    alltime_pos = int((await cur.fetchone())["pos"])
            else:
                cur = await conn.execute(
                    """
                    SELECT COALESCE(SUM(xp_amount), 0) AS xp
                    FROM xp_transactions
                    WHERE discord_id = ? AND xp_date >= ? AND xp_date <= ?
                    """,
                    (discord_id, week_start.isoformat(), week_end.isoformat()),
                )
                weekly_xp = int((await cur.fetchone())["xp"])

                cur = await conn.execute(
                    """
                    SELECT COALESCE(SUM(xp_amount), 0) AS xp
                    FROM xp_transactions
                    WHERE discord_id = ? AND xp_date >= ? AND xp_date <= ?
                    """,
                    (discord_id, month_start.isoformat(), month_end.isoformat()),
                )
                monthly_xp = int((await cur.fetchone())["xp"])

                alltime_pos = None
                if total_xp > 0:
                    cur = await conn.execute(
                        """
                        SELECT COUNT(*) + 1 AS pos FROM users
                        WHERE total_xp > ? OR (total_xp = ? AND discord_id < ?)
                        """,
                        (total_xp, total_xp, discord_id),
                    )
                    alltime_pos = int((await cur.fetchone())["pos"])

            weekly_pos = await self._compute_period_position(
                conn, discord_id, weekly_xp, total_xp, week_start.isoformat(), week_end.isoformat(), guild_id=guild_id
            )
            monthly_pos = await self._compute_period_position(
                conn, discord_id, monthly_xp, total_xp, month_start.isoformat(), month_end.isoformat(), guild_id=guild_id
            )

        rank_name, rank_emoji, rank_color = get_rank_info(level)
        return UserProfile(
            discord_id=discord_id,
            total_xp=total_xp,
            level=level,
            rank_name=rank_name,
            rank_emoji=rank_emoji,
            rank_color=rank_color,
            weekly_xp=weekly_xp,
            monthly_xp=monthly_xp,
            weekly_pos=weekly_pos,
            monthly_pos=monthly_pos,
            alltime_pos=alltime_pos,
            total_claims=total_claims,
            claimed_today=claimed_today,
            last_claim_date=last_claim_date,
            created_at=created_at,
        )

    @staticmethod
    async def _compute_period_position(
        conn: aiosqlite.Connection,
        discord_id: int,
        user_period_xp: int,
        user_total_xp: int,
        start_date: str,
        end_date: str,
        *,
        guild_id: int = 0,
    ) -> int | None:
        if user_period_xp <= 0:
            return None
        if guild_id > 0:
            cur = await conn.execute(
                """
                SELECT COUNT(*) + 1 AS pos FROM (
                    SELECT xt.discord_id, SUM(xt.xp_amount) AS pxp, gu.total_xp AS txp
                    FROM xp_transactions xt
                    JOIN guild_users gu ON gu.guild_id = xt.guild_id AND gu.discord_id = xt.discord_id
                    WHERE xt.guild_id = ? AND xt.xp_date >= ? AND xt.xp_date <= ?
                    GROUP BY xt.discord_id
                )
                WHERE pxp > ? OR (pxp = ? AND txp > ?) OR (pxp = ? AND txp = ? AND discord_id < ?)
                """,
                (
                    guild_id,
                    start_date,
                    end_date,
                    user_period_xp,
                    user_period_xp,
                    user_total_xp,
                    user_period_xp,
                    user_total_xp,
                    discord_id,
                ),
            )
        else:
            cur = await conn.execute(
                """
                SELECT COUNT(*) + 1 AS pos FROM (
                    SELECT xt.discord_id, SUM(xt.xp_amount) AS pxp, u.total_xp AS txp
                    FROM xp_transactions xt
                    JOIN users u ON u.discord_id = xt.discord_id
                    WHERE xt.xp_date >= ? AND xt.xp_date <= ?
                    GROUP BY xt.discord_id
                )
                WHERE pxp > ? OR (pxp = ? AND txp > ?) OR (pxp = ? AND txp = ? AND discord_id < ?)
                """,
                (
                    start_date,
                    end_date,
                    user_period_xp,
                    user_period_xp,
                    user_total_xp,
                    user_period_xp,
                    user_total_xp,
                    discord_id,
                ),
            )
        return int((await cur.fetchone())["pos"])

    async def get_leaderboard_message(self, guild_id: int) -> tuple[int, int] | None:
        conn = self._require_conn()
        async with self._lock:
            cur = await conn.execute(
                "SELECT channel_id, message_id FROM leaderboard_messages WHERE guild_id = ?",
                (guild_id,),
            )
            row = await cur.fetchone()
            if row is None:
                return None
            return int(row["channel_id"]), int(row["message_id"])

    async def set_leaderboard_message(
        self,
        guild_id: int,
        channel_id: int,
        message_id: int,
    ) -> None:
        conn = self._require_conn()
        async with self._lock:
            await conn.execute(
                """
                INSERT INTO leaderboard_messages (guild_id, channel_id, message_id, updated_at)
                VALUES (?, ?, ?, ?)
                ON CONFLICT(guild_id) DO UPDATE SET
                    channel_id = excluded.channel_id,
                    message_id = excluded.message_id,
                    updated_at = excluded.updated_at
                """,
                (guild_id, channel_id, message_id, utc_now_iso()),
            )
            await conn.commit()


# =============================================================================
# Discord Embed & Channel Management Helpers
# =============================================================================

_MEDALS = {1: "🥇", 2: "🥈", 3: "🥉"}


def _resolve_member_name(guild: discord.Guild | None, user_id: int, bot: discord.Client | None) -> tuple[str, str | None]:
    """Return (display_name, avatar_url) from cache without extra REST calls."""
    if guild is not None:
        member = guild.get_member(user_id)
        if member is not None:
            return member.display_name, member.display_avatar.url
    if bot is not None:
        user = bot.get_user(user_id)
        if user is not None:
            return user.display_name, user.display_avatar.url
    return f"<@{user_id}>", None


def _format_entries_lines(
    entries: list[LeaderboardEntry],
    guild: discord.Guild | None,
    bot: discord.Client | None,
    *,
    compact: bool = False,
) -> tuple[str, str | None]:
    if not entries:
        return "_No XP yet — chat in any channel to earn **5 XP**!_", None

    lines: list[str] = []
    top_avatar: str | None = None
    for entry in entries:
        _, avatar_url = _resolve_member_name(guild, entry.discord_id, bot)
        if entry.position == 1 and avatar_url:
            top_avatar = avatar_url
        rank_tag = f"`#{entry.position}`"
        mention = f"<@{entry.discord_id}>"
        if compact:
            lines.append(f"{rank_tag} {mention} • **{entry.xp:,}** XP")
        else:
            lines.append(
                f"{rank_tag} {mention} • **{entry.xp:,}** XP *(Lvl {entry.level})*"
            )
    return "\n".join(lines), top_avatar


_FALCON_TEAL = 0x20D9C4


async def build_period_embed(
    xp_db: XPDatabase,
    period: PeriodType,
    guild: discord.Guild | None,
    bot: discord.Client | None,
) -> discord.Embed:
    """Build a clean Falcon-style Top 10 embed for a single leaderboard period."""
    entries = await xp_db.get_leaderboard(period, guild_id=guild.id if guild else 0, limit=10)
    today = ist_now().date()

    if period == "weekly":
        start, end = get_week_bounds(today)
        title = "Weekly XP Leaderboard"
        subtitle = f"The rankings are updated in real-time! • `{start.strftime('%d %b')}` – `{end.strftime('%d %b')}`"
    elif period == "monthly":
        start, _ = get_month_bounds(today)
        title = "Monthly XP Leaderboard"
        subtitle = f"The rankings are updated in real-time! • `{start.strftime('%B %Y')}`"
    else:
        title = "All-Time XP Leaderboard"
        subtitle = "The rankings are updated in real-time!"

    body, _ = _format_entries_lines(entries, guild, bot, compact=False)
    embed = discord.Embed(
        title=title,
        description=f"{subtitle}\n\n{body}",
        color=_FALCON_TEAL,
    )
    embed.set_footer(text="Page 1/1 | Chat in any channel for 5 XP (20s cooldown) • Resets 00:00 IST")
    return embed


async def build_overview_embed(
    xp_db: XPDatabase,
    guild: discord.Guild | None,
    bot: discord.Client | None,
) -> discord.Embed:
    """Build the clean Falcon-style live leaderboard embed (Weekly, Monthly & All-Time)."""
    gid = guild.id if guild else 0
    weekly = await xp_db.get_leaderboard("weekly", guild_id=gid, limit=10)
    monthly = await xp_db.get_leaderboard("monthly", guild_id=gid, limit=10)
    alltime = await xp_db.get_leaderboard("alltime", guild_id=gid, limit=10)

    today = ist_now().date()
    w_start, w_end = get_week_bounds(today)
    m_start, _ = get_month_bounds(today)

    w_text, _ = _format_entries_lines(weekly, guild, bot, compact=True)
    m_text, _ = _format_entries_lines(monthly, guild, bot, compact=True)
    a_text, _ = _format_entries_lines(alltime, guild, bot, compact=True)

    embed = discord.Embed(
        title="XP Leaderboard",
        description="The rankings are updated in real-time!",
        color=_FALCON_TEAL,
    )
    embed.add_field(
        name=f"Weekly ({w_start.strftime('%d %b')}–{w_end.strftime('%d %b')})",
        value=w_text[:1024],
        inline=False,
    )
    embed.add_field(
        name=f"Monthly ({m_start.strftime('%B')})",
        value=m_text[:1024],
        inline=False,
    )
    embed.add_field(
        name="All-Time",
        value=a_text[:1024],
        inline=False,
    )
    embed.set_footer(text="Page 1/1 | Chat in any channel for 5 XP • NEXA TTS by bluenugget")
    return embed


class LeaderboardView(discord.ui.View):
    """Persistent button controls to switch between Weekly, Monthly, All-Time, and Overview."""

    def __init__(self, xp_db: XPDatabase, bot: discord.Client) -> None:
        super().__init__(timeout=None)
        self._xp_db = xp_db
        self._bot = bot

    async def _switch_embed(self, interaction: discord.Interaction, period: PeriodType | Literal["overview"]) -> None:
        t0 = time.perf_counter()
        await interaction.response.defer()
        if period == "overview":
            embed = await build_overview_embed(self._xp_db, interaction.guild, self._bot)
        else:
            embed = await build_period_embed(self._xp_db, period, interaction.guild, self._bot)
        await interaction.edit_original_response(embed=embed, view=self)
        logger.info("Leaderboard button '%s' updated in %.1fms", period, (time.perf_counter() - t0) * 1000)

    async def on_error(
        self,
        interaction: discord.Interaction,
        error: Exception,
        item: discord.ui.Item,
    ) -> None:
        logger.exception("Leaderboard button error (%s): %s", getattr(item, "custom_id", item), error)
        try:
            if interaction.response.is_done():
                await interaction.followup.send("Could not refresh leaderboard right now. Please try again.", ephemeral=True)
            else:
                await interaction.response.send_message("Could not refresh leaderboard right now. Please try again.", ephemeral=True)
        except discord.HTTPException:
            pass

    @discord.ui.button(
        label="Overview",
        emoji="📋",
        style=discord.ButtonStyle.secondary,
        custom_id="xp_lb:overview",
    )
    async def overview_btn(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await self._switch_embed(interaction, "overview")

    @discord.ui.button(
        label="Weekly",
        emoji="🥇",
        style=discord.ButtonStyle.primary,
        custom_id="xp_lb:weekly",
    )
    async def weekly_btn(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await self._switch_embed(interaction, "weekly")

    @discord.ui.button(
        label="Monthly",
        emoji="🥈",
        style=discord.ButtonStyle.primary,
        custom_id="xp_lb:monthly",
    )
    async def monthly_btn(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await self._switch_embed(interaction, "monthly")

    @discord.ui.button(
        label="All-Time",
        emoji="🏆",
        style=discord.ButtonStyle.success,
        custom_id="xp_lb:alltime",
    )
    async def alltime_btn(self, interaction: discord.Interaction, button: discord.ui.Button) -> None:
        await self._switch_embed(interaction, "alltime")


def build_rank_embed(profile: UserProfile, target: discord.abc.User) -> discord.Embed:
    """Build the /rank card embed showing XP, level, rank tier, and progress bar."""
    lvl_start = xp_for_level_start(profile.level)
    lvl_next = xp_required_for_next_level(profile.level)
    in_level = max(0, profile.total_xp - lvl_start)
    needed = max(1, lvl_next - lvl_start)
    bar = build_progress_bar(in_level, needed)

    pos_str = f"#{profile.alltime_pos}" if profile.alltime_pos else "Unranked"
    weekly_str = f"#{profile.weekly_pos}" if profile.weekly_pos else "Unranked"
    monthly_str = f"#{profile.monthly_pos}" if profile.monthly_pos else "Unranked"

    embed = discord.Embed(
        title=f"{profile.rank_emoji} {target.display_name} — {profile.rank_name}",
        color=profile.rank_color,
        timestamp=datetime.now(timezone.utc),
    )
    embed.set_thumbnail(url=target.display_avatar.url)
    embed.add_field(name="Level", value=f"**{profile.level}**", inline=True)
    embed.add_field(name="Total XP", value=f"**{profile.total_xp:,} XP**", inline=True)
    embed.add_field(name="All-Time Rank", value=f"**{pos_str}**", inline=True)
    embed.add_field(
        name=f"Progress to Level {profile.level + 1}",
        value=f"`{bar}` **{in_level:,} / {needed:,} XP** ({lvl_next:,} total needed)",
        inline=False,
    )
    embed.add_field(name="🥇 Weekly", value=f"{profile.weekly_xp:,} XP ({weekly_str})", inline=True)
    embed.add_field(name="🥈 Monthly", value=f"{profile.monthly_xp:,} XP ({monthly_str})", inline=True)
    embed.add_field(
        name="XP Rate",
        value="💬 **5 XP** / msg *(20s cooldown)*",
        inline=True,
    )
    embed.set_footer(text="Required XP = 100 × Level² • Asia/Kolkata")
    return embed


def build_profile_embed(profile: UserProfile, target: discord.abc.User) -> discord.Embed:
    """Build the /profile embed with user activity & claim statistics."""
    embed = build_rank_embed(profile, target)
    embed.title = f"📊 Profile — {target.display_name}"
    embed.add_field(name="Total Daily Claims", value=f"**{profile.total_claims}**", inline=True)
    embed.add_field(
        name="Last Claim (IST)",
        value=f"`{profile.last_claim_date}`" if profile.last_claim_date else "Never",
        inline=True,
    )
    embed.add_field(
        name="Next Reset",
        value=f"<t:{next_daily_reset_timestamp()}:R>",
        inline=True,
    )
    return embed


async def ensure_leaderboard_channel(guild: discord.Guild) -> discord.TextChannel | None:
    """Find or create the read-only 🏆・leaderboard channel without duplicates."""
    existing = discord.utils.get(guild.text_channels, name=LEADERBOARD_CHANNEL_NAME)
    if existing is not None:
        return existing

    me = guild.me
    if me is None or not guild.me.guild_permissions.manage_channels:
        logger.error(
            "Cannot create '%s' in guild %s (%s): missing 'Manage Channels' permission.",
            LEADERBOARD_CHANNEL_NAME,
            guild.name,
            guild.id,
        )
        return None

    gp = me.guild_permissions
    is_admin = bool(getattr(gp, "administrator", False))

    def _can(perm: str) -> bool:
        return is_admin or bool(getattr(gp, perm, False))

    everyone_kw: dict[str, bool] = {}
    if _can("view_channel"):
        everyone_kw["view_channel"] = True
    if _can("send_messages"):
        everyone_kw["send_messages"] = False
    if _can("add_reactions"):
        everyone_kw["add_reactions"] = False
    if _can("create_public_threads"):
        everyone_kw["create_public_threads"] = False
    if _can("create_private_threads"):
        everyone_kw["create_private_threads"] = False
    if _can("send_messages_in_threads"):
        everyone_kw["send_messages_in_threads"] = False

    bot_kw: dict[str, bool] = {}
    for perm in ("view_channel", "send_messages", "embed_links", "read_message_history", "manage_messages"):
        if _can(perm):
            bot_kw[perm] = True

    overwrites: dict[discord.Role | discord.Member, discord.PermissionOverwrite] = {}
    if everyone_kw:
        overwrites[guild.default_role] = discord.PermissionOverwrite(**everyone_kw)
    if bot_kw:
        overwrites[me] = discord.PermissionOverwrite(**bot_kw)

    topic = "Live TTS Daily XP Leaderboard (Weekly • Monthly • All-Time). Send `tts daily` in chat to earn 20 XP/day!"
    reason = "Automatic XP Leaderboard channel setup"

    try:
        channel = await guild.create_text_channel(
            name=LEADERBOARD_CHANNEL_NAME,
            overwrites=overwrites,
            topic=topic,
            reason=reason,
        )
        logger.info("Created leaderboard channel '%s' (%s) in guild %s", channel.name, channel.id, guild.id)
        return channel
    except discord.Forbidden:
        logger.warning(
            "Overwrites rejected creating '%s' in guild %s; retrying without overwrites.",
            LEADERBOARD_CHANNEL_NAME,
            guild.id,
        )
    except discord.HTTPException as exc:
        logger.error("Failed creating leaderboard channel in guild %s: %s", guild.id, exc)
        return None

    try:
        channel = await guild.create_text_channel(
            name=LEADERBOARD_CHANNEL_NAME,
            topic=topic,
            reason=reason,
        )
        try:
            await channel.set_permissions(guild.default_role, send_messages=False, reason=reason)
        except (discord.Forbidden, discord.HTTPException):
            pass
        logger.info("Created leaderboard channel '%s' (%s) in guild %s (fallback).", channel.name, channel.id, guild.id)
        return channel
    except discord.Forbidden as exc:
        logger.error(
            "Forbidden creating '%s' in guild %s (%s): %s",
            LEADERBOARD_CHANNEL_NAME,
            guild.name,
            guild.id,
            exc.text or "Missing Manage Channels",
        )
        return None
    except discord.HTTPException as exc:
        logger.error("Failed creating leaderboard channel in guild %s: %s", guild.id, exc)
        return None


async def update_guild_leaderboard_message(
    xp_db: XPDatabase,
    bot: discord.Client,
    guild: discord.Guild,
    view: LeaderboardView,
) -> bool:
    """Create or edit the single live leaderboard message in 🏆・leaderboard."""
    channel = await ensure_leaderboard_channel(guild)
    if channel is None:
        return False

    me = guild.me
    if me is not None:
        perms = channel.permissions_for(me)
        if not perms.view_channel or not perms.send_messages or not perms.embed_links:
            logger.error(
                "Missing permissions in '%s' (guild %s): need View Channel, Send Messages, Embed Links.",
                channel.name,
                guild.id,
            )
            return False

    embed = await build_overview_embed(xp_db, guild, bot)
    stored = await xp_db.get_leaderboard_message(guild.id)

    # 1. Try editing stored message ID first.
    if stored is not None and stored[0] == channel.id:
        try:
            msg = await channel.fetch_message(stored[1])
            await msg.edit(embed=embed, view=view)
            return True
        except discord.NotFound:
            pass
        except discord.Forbidden:
            logger.error("Forbidden editing leaderboard message in guild %s.", guild.id)
            return False
        except discord.HTTPException as exc:
            logger.warning("Failed fetching/editing leaderboard message in guild %s: %s", guild.id, exc)

    # 2. Look for an existing bot message in the channel before creating a new one.
    if bot.user is not None:
        try:
            async for old_msg in channel.history(limit=25):
                if old_msg.author.id == bot.user.id and old_msg.embeds:
                    await old_msg.edit(embed=embed, view=view)
                    await xp_db.set_leaderboard_message(guild.id, channel.id, old_msg.id)
                    return True
        except (discord.Forbidden, discord.HTTPException):
            pass

    # 3. Send initial live leaderboard message and persist its ID.
    try:
        sent = await channel.send(embed=embed, view=view)
        await xp_db.set_leaderboard_message(guild.id, channel.id, sent.id)
        logger.info("Posted live leaderboard message %s in guild %s.", sent.id, guild.id)
        return True
    except discord.Forbidden:
        logger.error("Forbidden sending leaderboard message in guild %s.", guild.id)
        return False
    except discord.HTTPException as exc:
        logger.error("Failed sending leaderboard message in guild %s: %s", guild.id, exc)
        return False
