"""Comprehensive tests for XP, leveling, timezone resets, archiving, and leaderboard channel."""

from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import discord
import pytest

from bot import GoogleTTSBot, detect_ffmpeg_path
from xp_system import (
    DAILY_XP_REWARD,
    IST,
    LEADERBOARD_CHANNEL_NAME,
    LeaderboardView,
    XPDatabase,
    ensure_leaderboard_channel,
    get_rank_info,
    is_daily_claim_phrase,
    level_from_xp,
    update_guild_leaderboard_message,
)


def test_daily_phrase_matching() -> None:
    assert is_daily_claim_phrase("tts daily") is True
    assert is_daily_claim_phrase("TTS DAILY") is True
    assert is_daily_claim_phrase("  Tts   Daily  ") is True
    assert is_daily_claim_phrase("tts daily bhai") is False
    assert is_daily_claim_phrase("hello tts daily") is False
    assert is_daily_claim_phrase("tts") is False
    assert is_daily_claim_phrase("") is False


def test_level_formula_and_rank_tiers() -> None:
    assert level_from_xp(0) == 1
    assert level_from_xp(99) == 1
    assert level_from_xp(100) == 2
    assert level_from_xp(399) == 2
    assert level_from_xp(400) == 3
    assert level_from_xp(900) == 4
    assert get_rank_info(1)[0] == "Bronze"
    assert get_rank_info(5)[0] == "Bronze"
    assert get_rank_info(6)[0] == "Silver"
    assert get_rank_info(11)[0] == "Gold"
    assert get_rank_info(21)[0] == "Platinum"
    assert get_rank_info(31)[0] == "Diamond"
    assert get_rank_info(41)[0] == "Master"
    assert get_rank_info(51)[0] == "Legend"


@pytest.mark.asyncio
async def test_daily_claim_duplicate_protection_and_ist_reset(tmp_path: Path) -> None:
    db = XPDatabase(tmp_path / "xp.db")
    await db.initialize()
    try:
        day1_night = datetime(2026, 12, 21, 23, 55, tzinfo=IST)
        day1_same = datetime(2026, 12, 21, 23, 59, tzinfo=IST)
        day2_morning = datetime(2026, 12, 22, 0, 1, tzinfo=IST)

        # First claim succeeds with exact 20 XP
        r1 = await db.claim_daily_xp(101, guild_id=1, now=day1_night)
        assert r1.awarded is True
        assert r1.xp_awarded == DAILY_XP_REWARD == 20
        assert r1.total_xp == 20
        assert r1.new_level == 1

        # Duplicate claim on same IST day (even different guild/channel) is blocked
        r_dup = await db.claim_daily_xp(101, guild_id=2, now=day1_same)
        assert r_dup.awarded is False
        assert r_dup.already_claimed is True
        assert r_dup.total_xp == 20

        # Concurrent spam claims only award once atomically
        import asyncio
        concurrent = await asyncio.gather(
            *[db.claim_daily_xp(202, guild_id=1, now=day1_night) for _ in range(5)]
        )
        assert sum(1 for c in concurrent if c.awarded) == 1
        assert sum(1 for c in concurrent if c.already_claimed) == 4

        # Next IST day at 00:01 resets daily claim and awards +20 XP
        r2 = await db.claim_daily_xp(101, guild_id=1, now=day2_morning)
        assert r2.awarded is True
        assert r2.total_xp == 40
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_weekly_monthly_alltime_rollover_and_archiving(tmp_path: Path) -> None:
    db = XPDatabase(tmp_path / "periods.db")
    await db.initialize()
    try:
        # Sunday Dec 20, 2026 (week Mon Dec 14 - Sun Dec 20)
        sun_dec20 = datetime(2026, 12, 20, 12, 0, tzinfo=IST)
        # Monday Dec 21, 2026 (new week Mon Dec 21 - Sun Dec 27, same month Dec)
        mon_dec21 = datetime(2026, 12, 21, 0, 5, tzinfo=IST)
        # Friday Jan 1, 2027 (new month Jan 2027)
        fri_jan01 = datetime(2027, 1, 1, 10, 0, tzinfo=IST)

        await db.claim_daily_xp(10, guild_id=1, now=sun_dec20)
        await db.claim_daily_xp(20, guild_id=1, now=sun_dec20)
        await db.claim_daily_xp(10, guild_id=1, now=mon_dec21)

        # Weekly leaderboard on Dec 21 only has user 10 (20 XP); monthly has 10 (40) & 20 (20)
        weekly = await db.get_leaderboard("weekly", now=mon_dec21)
        monthly = await db.get_leaderboard("monthly", now=mon_dec21)
        alltime = await db.get_leaderboard("alltime", now=mon_dec21)
        assert [(e.discord_id, e.xp) for e in weekly] == [(10, 20)]
        assert [(e.discord_id, e.xp) for e in monthly] == [(10, 40), (20, 20)]
        assert [(e.discord_id, e.xp) for e in alltime] == [(10, 40), (20, 20)]

        # Previous week should be archived
        archived_weeks = await db.get_archived_periods("weekly")
        assert len(archived_weeks) >= 1
        assert archived_weeks[0]["start_date"] == "2026-12-14"
        assert archived_weeks[0]["end_date"] == "2026-12-20"
        assert len(archived_weeks[0]["snapshot"]) == 2

        # Rollover into Jan 2027 archives December monthly period while preserving lifetime XP
        await db.claim_daily_xp(20, guild_id=1, now=fri_jan01)
        jan_monthly = await db.get_leaderboard("monthly", now=fri_jan01)
        jan_alltime = await db.get_leaderboard("alltime", now=fri_jan01)
        assert [(e.discord_id, e.xp) for e in jan_monthly] == [(20, 20)]
        assert [(e.discord_id, e.xp) for e in jan_alltime] == [(10, 40), (20, 40)]

        archived_months = await db.get_archived_periods("monthly")
        assert any(p["start_date"] == "2026-12-01" for p in archived_months)
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_leaderboard_channel_creation_and_message_update(tmp_path: Path) -> None:
    db = XPDatabase(tmp_path / "lb.db")
    await db.initialize()
    try:
        bot = GoogleTTSBot(ffmpeg_path=detect_ffmpeg_path(), xp_db_path=tmp_path / "lb2.db")
        await bot.xp_db.initialize()
        bot.leaderboard_view = LeaderboardView(db, bot)

        # Case 1: Missing permission -> logs clearly, does not crash
        no_perm_guild = SimpleNamespace(
            id=99,
            name="NoPerm",
            text_channels=[],
            default_role=object(),
            me=SimpleNamespace(guild_permissions=SimpleNamespace(manage_channels=False)),
        )
        assert await ensure_leaderboard_channel(no_perm_guild) is None  # type: ignore[arg-type]

        # Case 2: Creates channel once, then edits existing message instead of resending
        sent_msg = SimpleNamespace(id=777, edit=AsyncMock())
        created_channel = SimpleNamespace(
            id=555,
            name=LEADERBOARD_CHANNEL_NAME,
            permissions_for=lambda me: SimpleNamespace(view_channel=True, send_messages=True, embed_links=True),
            send=AsyncMock(return_value=sent_msg),
            fetch_message=AsyncMock(return_value=sent_msg),
        )

        class _HashableObj:
            def __init__(self, **kwargs) -> None:
                self.__dict__.update(kwargs)

        guild = SimpleNamespace(
            id=1,
            name="TestGuild",
            icon=None,
            text_channels=[],
            default_role=_HashableObj(name="@everyone"),
            me=_HashableObj(
                guild_permissions=SimpleNamespace(
                    manage_channels=True,
                    view_channel=True,
                    send_messages=True,
                    embed_links=True,
                )
            ),
            get_member=lambda uid: None,
        )

        async def _create_text_channel(**kwargs):
            # Regular members cannot send messages in leaderboard channel
            assert kwargs["overwrites"][guild.default_role].send_messages is False
            guild.text_channels.append(created_channel)
            return created_channel

        guild.create_text_channel = _create_text_channel

        assert await update_guild_leaderboard_message(db, bot, guild, bot.leaderboard_view) is True  # type: ignore[arg-type]
        assert len(guild.text_channels) == 1
        assert created_channel.send.await_count == 1

        # Second call reuses existing channel & edits existing message (no duplicate!)
        assert await update_guild_leaderboard_message(db, bot, guild, bot.leaderboard_view) is True  # type: ignore[arg-type]
        assert len(guild.text_channels) == 1
        assert created_channel.send.await_count == 1
        assert sent_msg.edit.await_count == 1

        # Verify all required slash commands registered alongside existing TTS commands
        names = {c.name for c in bot.tree.get_commands()}
        assert {"rank", "profile", "leaderboard", "join", "leave", "tts", "lang"}.issubset(names)
        lb_group = bot.tree.get_command("leaderboard")
        assert {"weekly", "monthly", "alltime"}.issubset({s.name for s in lb_group.commands})  # type: ignore[attr-defined]
        await bot.close()
    finally:
        await db.close()


@pytest.mark.asyncio
async def test_first_message_welcome_persists_and_awards_zero_xp(tmp_path: Path) -> None:
    db_path = tmp_path / "welcome.db"
    db = XPDatabase(db_path)
    await db.initialize()
    try:
        is_first, lvl = await db.register_first_message_user(1, 500)
        assert (is_first, lvl) == (True, 1)

        # Repeat message never re-welcomes
        is_again, lvl2 = await db.register_first_message_user(1, 500)
        assert (is_again, lvl2) == (False, 1)

        # Different guild is independent
        other_guild_first, _ = await db.register_first_message_user(2, 500)
        assert other_guild_first is True

        # Zero XP was granted by normal first message
        profile = await db.get_user_profile(500)
        assert profile.total_xp == 0
        assert profile.level == 1
    finally:
        await db.close()

    # Persists across restart
    db2 = XPDatabase(db_path)
    await db2.initialize()
    try:
        assert db2.is_user_welcomed(1, 500) is True
        assert await db2.register_first_message_user(1, 500) == (False, 1)
    finally:
        await db2.close()


@pytest.mark.asyncio
async def test_automatic_chat_xp_and_cooldown(tmp_path: Path) -> None:
    db = XPDatabase(tmp_path / "chat_xp.db")
    await db.initialize()
    try:
        r1 = await db.award_message_xp(777, guild_id=1, xp_amount=5, cooldown_seconds=20.0)
        assert r1.awarded is True and r1.xp_awarded == 5 and r1.total_xp == 5

        # Spam message within 20s is throttled
        r_spam = await db.award_message_xp(777, guild_id=1, xp_amount=5, cooldown_seconds=20.0)
        assert r_spam.awarded is False and r_spam.xp_awarded == 0

        # Appears automatically on Weekly, Monthly, and All-Time leaderboards
        for period in ("weekly", "monthly", "alltime"):
            lb = await db.get_leaderboard(period, guild_id=1)  # type: ignore[arg-type]
            assert [(e.discord_id, e.xp) for e in lb] == [(777, 5)]

        # Second guild has completely separate XP and leaderboard
        r_g2 = await db.award_message_xp(777, guild_id=2, xp_amount=10, cooldown_seconds=20.0)
        assert r_g2.awarded is True and r_g2.total_xp == 10
        for period in ("weekly", "monthly", "alltime"):
            lb1 = await db.get_leaderboard(period, guild_id=1)  # type: ignore[arg-type]
            lb2 = await db.get_leaderboard(period, guild_id=2)  # type: ignore[arg-type]
            assert [(e.discord_id, e.xp) for e in lb1] == [(777, 5)]
            assert [(e.discord_id, e.xp) for e in lb2] == [(777, 10)]
        p1 = await db.get_user_profile(777, guild_id=1)
        p2 = await db.get_user_profile(777, guild_id=2)
        assert p1.total_xp == 5 and p2.total_xp == 10
    finally:
        await db.close()
