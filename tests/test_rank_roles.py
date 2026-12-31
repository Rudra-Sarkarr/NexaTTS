"""Tests for Automatic Rank Role Management & /setup command."""

from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import discord
import pytest

from bot import GoogleTTSBot, detect_ffmpeg_path
from rank_roles import (
    LEVEL_UP_CHANNEL_NAME,
    RANK_ROLE_SPECS,
    ensure_rank_config_schema,
    get_guild_rank_config,
    get_rank_spec_for_level,
    run_guild_desetup,
    run_guild_setup,
    sync_member_rank_role,
)
from xp_system import LEADERBOARD_CHANNEL_NAME, XPDatabase


class _FakeRole:
    def __init__(self, role_id: int, name: str, position: int = 1, color: int = 0, guild=None) -> None:
        self.id = role_id
        self.name = name
        self.position = position
        self.color = color
        self._guild = guild

    async def delete(self, reason=None):
        if self._guild is not None:
            self._guild.roles = [r for r in self._guild.roles if r.id != self.id]


class _FakeTextChannel:
    def __init__(self, channel_id: int, name: str, overwrites=None, guild=None) -> None:
        self.id = channel_id
        self.name = name
        self.mention = f"<#{channel_id}>"
        self.overwrites = overwrites or {}
        self.send = AsyncMock()
        self.set_permissions = AsyncMock()
        self._guild = guild

    def permissions_for(self, me):
        return SimpleNamespace(view_channel=True, send_messages=True, embed_links=True)

    async def delete(self, reason=None):
        if self._guild is not None:
            self._guild.text_channels = [c for c in self._guild.text_channels if c.id != self.id]


class _FakeBotMember:
    def __init__(self, *, manage_roles: bool, manage_channels: bool, bot_pos: int) -> None:
        self.id = 999
        self.top_role = _FakeRole(999, "BotRole", position=bot_pos)
        self.guild_permissions = SimpleNamespace(
            manage_roles=manage_roles,
            manage_channels=manage_channels,
        )


class _FakeGuild:
    def __init__(self, guild_id: int, *, manage_roles: bool = True, manage_channels: bool = True, bot_pos: int = 100) -> None:
        self.id = guild_id
        self.name = f"Guild-{guild_id}"
        self.roles: list[_FakeRole] = []
        self.text_channels: list[_FakeTextChannel] = []
        self.default_role = _FakeRole(0, "@everyone", position=0)
        self.me = _FakeBotMember(
            manage_roles=manage_roles,
            manage_channels=manage_channels,
            bot_pos=bot_pos,
        )
        self._next_id = guild_id * 100

    def get_role(self, role_id: int):
        return next((r for r in self.roles if r.id == role_id), None)

    def get_channel(self, channel_id: int):
        return next((c for c in self.text_channels if c.id == channel_id), None)

    async def create_role(self, **kwargs):
        # Verify zero administrative or unnecessary permissions requested
        assert kwargs["permissions"] == discord.Permissions.none()
        self._next_id += 1
        role = _FakeRole(self._next_id, kwargs["name"], position=5, color=kwargs["color"].value, guild=self)
        self.roles.append(role)
        return role

    async def create_text_channel(self, **kwargs):
        # When overwrites are passed, regular members must not be able to send messages
        if "overwrites" in kwargs and self.default_role in kwargs["overwrites"]:
            assert kwargs["overwrites"][self.default_role].send_messages in (False, None)
        self._next_id += 1
        ch = _FakeTextChannel(self._next_id, kwargs["name"], overwrites=kwargs.get("overwrites"), guild=self)
        self.text_channels.append(ch)
        return ch


class _FakeMember:
    def __init__(self, member_id: int, roles: list[_FakeRole] | None = None, *, is_admin: bool = True, bot: bool = False) -> None:
        self.id = member_id
        self.bot = bot
        self.mention = f"<@{member_id}>"
        self.display_name = f"User{member_id}"
        self.display_avatar = SimpleNamespace(url="https://example.com/avatar.png")
        self.roles: list[_FakeRole] = list(roles or [])
        self.guild_permissions = SimpleNamespace(administrator=is_admin)
        self.add_calls = 0
        self.remove_calls = 0

    async def add_roles(self, *roles, reason=None):
        self.add_calls += 1
        for r in roles:
            if r not in self.roles:
                self.roles.append(r)

    async def remove_roles(self, *roles, reason=None):
        self.remove_calls += 1
        ids = {r.id for r in roles}
        self.roles = [r for r in self.roles if r.id not in ids]


def test_all_seven_rank_specs_and_colors() -> None:
    expected = [
        (1, "Bronze", "🥉 Bronze", 0xCD7F32),
        (5, "Bronze", "🥉 Bronze", 0xCD7F32),
        (6, "Silver", "🥈 Silver", 0xC0C0C0),
        (10, "Silver", "🥈 Silver", 0xC0C0C0),
        (11, "Gold", "🥇 Gold", 0xFFD700),
        (20, "Gold", "🥇 Gold", 0xFFD700),
        (21, "Platinum", "💠 Platinum", 0x5BC0BE),
        (30, "Platinum", "💠 Platinum", 0x5BC0BE),
        (31, "Diamond", "💎 Diamond", 0x56B4E9),
        (40, "Diamond", "💎 Diamond", 0x56B4E9),
        (41, "Master", "👑 Master", 0x9B59B6),
        (50, "Master", "👑 Master", 0x9B59B6),
        (51, "Legend", "🌟 Legend", 0xE74C3C),
        (99, "Legend", "🌟 Legend", 0xE74C3C),
    ]
    assert len(RANK_ROLE_SPECS) == 7
    assert get_rank_spec_for_level(0) is None
    for lvl, label, disp, color in expected:
        spec = get_rank_spec_for_level(lvl)
        assert spec is not None
        assert (spec.label, spec.display_name, spec.color_int) == (label, disp, color)


@pytest.mark.asyncio
async def test_setup_idempotency_permissions_and_multi_guild_persistence(tmp_path: Path) -> None:
    db_path = tmp_path / "ranks.db"
    xp_db = XPDatabase(db_path)
    await xp_db.initialize()
    await ensure_rank_config_schema(xp_db)

    try:
        # 1. Missing permissions fail cleanly without creating resources
        bad_guild = _FakeGuild(1, manage_roles=False, manage_channels=False)
        non_admin = _FakeMember(10, is_admin=False)
        embed, ok, cfg = await run_guild_setup(bad_guild, non_admin, xp_db)  # type: ignore[arg-type]
        assert ok is False and cfg is None
        assert len(bad_guild.roles) == 0 and len(bad_guild.text_channels) == 0
        assert "Failed" in (embed.footer.text or "")

        # 2. First /setup creates 7 roles and 2 channels
        g1 = _FakeGuild(111)
        admin = _FakeMember(1, is_admin=True)
        embed1, ok1, cfg1 = await run_guild_setup(g1, admin, xp_db)  # type: ignore[arg-type]
        assert ok1 is True and cfg1 is not None and cfg1.setup_completed is True
        assert len(g1.roles) == 7
        assert {c.name for c in g1.text_channels} == {LEADERBOARD_CHANNEL_NAME, LEVEL_UP_CHANNEL_NAME}
        assert "Successfully configured!" in (embed1.footer.text or "")

        # 3. Repeated /setup reuses existing roles/channels with zero duplicates
        embed2, ok2, cfg2 = await run_guild_setup(g1, admin, xp_db)  # type: ignore[arg-type]
        assert ok2 is True and cfg2 is not None
        assert len(g1.roles) == 7
        assert len(g1.text_channels) == 2
        assert cfg2.bronze_role_id == cfg1.bronze_role_id
        assert cfg2.leaderboard_channel_id == cfg1.leaderboard_channel_id

        # 4. Independent second guild configuration
        g2 = _FakeGuild(222)
        _, ok_g2, cfg_g2 = await run_guild_setup(g2, admin, xp_db)  # type: ignore[arg-type]
        assert ok_g2 is True and cfg_g2 is not None
        assert cfg_g2.guild_id == 222
        assert cfg_g2.bronze_role_id != cfg1.bronze_role_id
    finally:
        await xp_db.close()

    # 5. Simulate restart: reopen DB and verify persistence
    xp_db_reopened = XPDatabase(db_path)
    await xp_db_reopened.initialize()
    try:
        loaded1 = await get_guild_rank_config(xp_db_reopened, 111)
        loaded2 = await get_guild_rank_config(xp_db_reopened, 222)
        assert loaded1 is not None and loaded1.setup_completed is True
        assert loaded2 is not None and loaded2.setup_completed is True
        assert loaded1.leaderboard_channel_id != loaded2.leaderboard_channel_id
    finally:
        await xp_db_reopened.close()


@pytest.mark.asyncio
async def test_role_automation_skipping_noop_unrelated_and_hierarchy(tmp_path: Path) -> None:
    xp_db = XPDatabase(tmp_path / "sync.db")
    await xp_db.initialize()
    try:
        guild = _FakeGuild(333, bot_pos=50)
        admin = _FakeMember(1, is_admin=True)
        _, ok, cfg = await run_guild_setup(guild, admin, xp_db)  # type: ignore[arg-type]
        assert ok is True and cfg is not None

        unrelated = _FakeRole(7777, "Server Booster", position=10)
        member = _FakeMember(42, roles=[unrelated])

        # Assign Bronze (Level 1)
        r1 = await sync_member_rank_role(guild, member, 1, xp_db, total_xp=20, old_level=0, announce_if_changed=True)  # type: ignore[arg-type]
        assert r1.changed is True and r1.assigned_role == "🥉 Bronze" and r1.announced is True
        assert unrelated in member.roles
        assert member.add_calls == 1 and member.remove_calls == 0

        # No-op when role is already correct (zero extra API requests!)
        r_noop = await sync_member_rank_role(guild, member, 3, xp_db, total_xp=500, old_level=2, announce_if_changed=True)  # type: ignore[arg-type]
        assert r_noop.changed is False and r_noop.skipped_reason == "already_synced"
        assert member.add_calls == 1 and member.remove_calls == 0

        # Skip tiers: Bronze (Lvl 3) -> Gold (Lvl 12), removes Bronze, keeps unrelated role, announces!
        r_skip = await sync_member_rank_role(guild, member, 12, xp_db, total_xp=12200, old_level=3, announce_if_changed=True)  # type: ignore[arg-type]
        assert r_skip.changed is True and r_skip.assigned_role == "🥇 Gold"
        assert r_skip.removed_roles == ("🥉 Bronze",)
        assert r_skip.announced is True
        assert {r.name for r in member.roles} == {"Server Booster", "🥇 Gold"}

        lvl_up_ch = guild.get_channel(cfg.level_up_channel_id)  # type: ignore[arg-type]
        assert lvl_up_ch.send.await_count == 2

        # Level < 1 removes rank role and assigns none
        r_zero = await sync_member_rank_role(guild, member, 0, xp_db)  # type: ignore[arg-type]
        assert r_zero.changed is True and r_zero.assigned_role is None
        assert {r.name for r in member.roles} == {"Server Booster"}

        # Hierarchy block: bot role moved below Legend role -> returns clear error
        legend_role = guild.get_role(cfg.legend_role_id)  # type: ignore[arg-type]
        legend_role.position = 90
        r_hier = await sync_member_rank_role(guild, member, 55, xp_db)  # type: ignore[arg-type]
        assert r_hier.changed is False and r_hier.error == "hierarchy_blocked:legend"

        # Verify /setup and /desetup slash commands registered alongside existing TTS & XP commands
        bot = GoogleTTSBot(ffmpeg_path=detect_ffmpeg_path(), xp_db_path=tmp_path / "b.db")
        assert bot.tree.get_command("setup") is not None
        assert bot.tree.get_command("desetup") is not None
        assert {"join", "leave", "rank", "profile", "leaderboard", "setup", "desetup", "help"}.issubset(
            {c.name for c in bot.tree.get_commands()}
        )
        await bot.close()

        # Reset legend role below bot so /desetup can remove all 7 rank roles
        legend_role.position = 5
        # Verify /desetup removes only managed rank roles & setup channels (keeps unrelated role)
        guild.roles.append(unrelated)
        other_ch = _FakeTextChannel(99999, "general", guild=guild)
        guild.text_channels.append(other_ch)
        desetup_embed, desetup_ok = await run_guild_desetup(guild, admin, xp_db)  # type: ignore[arg-type]
        assert desetup_ok is True
        assert "DESETUP" in (desetup_embed.title or "")
        assert [r.name for r in guild.roles] == ["Server Booster"]
        assert [c.name for c in guild.text_channels] == ["general"]
        assert await get_guild_rank_config(xp_db, guild.id) is None
    finally:
        await xp_db.close()
