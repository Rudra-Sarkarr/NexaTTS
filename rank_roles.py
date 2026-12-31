"""Automatic Rank Role Management & /setup Command System."""

from __future__ import annotations

import logging
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Literal

import discord

from xp_system import LEADERBOARD_CHANNEL_NAME, XPDatabase, utc_now_iso

logger = logging.getLogger("google_tts_bot.rank_roles")

LEVEL_UP_CHANNEL_NAME = "📢・level-up"


@dataclass(frozen=True, slots=True)
class RankRoleSpec:
    """Definition for a single automatic rank role."""

    key: Literal["bronze", "silver", "gold", "platinum", "diamond", "master", "legend"]
    label: str
    display_name: str
    min_level: int
    max_level: int | None
    color_int: int

    @property
    def db_column(self) -> str:
        return f"{self.key}_role_id"


RANK_ROLE_SPECS: tuple[RankRoleSpec, ...] = (
    RankRoleSpec("bronze", "Bronze", "🥉 Bronze", 1, 5, 0xCD7F32),
    RankRoleSpec("silver", "Silver", "🥈 Silver", 6, 10, 0xC0C0C0),
    RankRoleSpec("gold", "Gold", "🥇 Gold", 11, 20, 0xFFD700),
    RankRoleSpec("platinum", "Platinum", "💠 Platinum", 21, 30, 0x5BC0BE),
    RankRoleSpec("diamond", "Diamond", "💎 Diamond", 31, 40, 0x56B4E9),
    RankRoleSpec("master", "Master", "👑 Master", 41, 50, 0x9B59B6),
    RankRoleSpec("legend", "Legend", "🌟 Legend", 51, None, 0xE74C3C),
)


def get_rank_spec_for_level(level: int) -> RankRoleSpec | None:
    """Return the matching RankRoleSpec for a level, or None if below Level 1."""
    if level < 1:
        return None
    for spec in RANK_ROLE_SPECS:
        if level >= spec.min_level and (spec.max_level is None or level <= spec.max_level):
            return spec
    return RANK_ROLE_SPECS[-1]


@dataclass(slots=True)
class GuildRankConfig:
    """Persisted per-guild role & channel configuration for automatic rank roles."""

    guild_id: int
    bronze_role_id: int | None = None
    silver_role_id: int | None = None
    gold_role_id: int | None = None
    platinum_role_id: int | None = None
    diamond_role_id: int | None = None
    master_role_id: int | None = None
    legend_role_id: int | None = None
    leaderboard_channel_id: int | None = None
    level_up_channel_id: int | None = None
    setup_completed: bool = False
    updated_at: str = ""

    def get_role_id(self, key: str) -> int | None:
        return getattr(self, f"{key}_role_id", None)

    def set_role_id(self, key: str, role_id: int | None) -> None:
        setattr(self, f"{key}_role_id", role_id)

    def all_role_ids(self) -> set[int]:
        ids: set[int] = set()
        for spec in RANK_ROLE_SPECS:
            rid = self.get_role_id(spec.key)
            if rid is not None:
                ids.add(rid)
        return ids


@dataclass(frozen=True, slots=True)
class RoleSyncResult:
    """Outcome of synchronizing a member's rank roles."""

    changed: bool
    assigned_role: str | None = None
    removed_roles: tuple[str, ...] = ()
    announced: bool = False
    skipped_reason: str | None = None
    error: str | None = None


async def ensure_rank_config_schema(xp_db: XPDatabase) -> None:
    """Ensure the guild_rank_configs table exists in the shared SQLite database."""
    conn = xp_db._require_conn()
    async with xp_db._lock:
        await conn.execute(
            """
            CREATE TABLE IF NOT EXISTS guild_rank_configs (
                guild_id INTEGER PRIMARY KEY,
                bronze_role_id INTEGER,
                silver_role_id INTEGER,
                gold_role_id INTEGER,
                platinum_role_id INTEGER,
                diamond_role_id INTEGER,
                master_role_id INTEGER,
                legend_role_id INTEGER,
                leaderboard_channel_id INTEGER,
                level_up_channel_id INTEGER,
                setup_completed INTEGER NOT NULL DEFAULT 0,
                updated_at TEXT NOT NULL
            );
            """
        )
        await conn.commit()


async def get_guild_rank_config(xp_db: XPDatabase, guild_id: int) -> GuildRankConfig | None:
    """Fetch persisted rank role configuration for a guild, or None if absent."""
    await ensure_rank_config_schema(xp_db)
    conn = xp_db._require_conn()
    async with xp_db._lock:
        cur = await conn.execute(
            "SELECT * FROM guild_rank_configs WHERE guild_id = ?",
            (guild_id,),
        )
        row = await cur.fetchone()
    if row is None:
        return None
    return GuildRankConfig(
        guild_id=int(row["guild_id"]),
        bronze_role_id=int(row["bronze_role_id"]) if row["bronze_role_id"] is not None else None,
        silver_role_id=int(row["silver_role_id"]) if row["silver_role_id"] is not None else None,
        gold_role_id=int(row["gold_role_id"]) if row["gold_role_id"] is not None else None,
        platinum_role_id=int(row["platinum_role_id"]) if row["platinum_role_id"] is not None else None,
        diamond_role_id=int(row["diamond_role_id"]) if row["diamond_role_id"] is not None else None,
        master_role_id=int(row["master_role_id"]) if row["master_role_id"] is not None else None,
        legend_role_id=int(row["legend_role_id"]) if row["legend_role_id"] is not None else None,
        leaderboard_channel_id=(
            int(row["leaderboard_channel_id"]) if row["leaderboard_channel_id"] is not None else None
        ),
        level_up_channel_id=(
            int(row["level_up_channel_id"]) if row["level_up_channel_id"] is not None else None
        ),
        setup_completed=bool(row["setup_completed"]),
        updated_at=str(row["updated_at"]),
    )


async def save_guild_rank_config(xp_db: XPDatabase, config: GuildRankConfig) -> None:
    """Persist a guild's rank role & channel configuration atomically."""
    await ensure_rank_config_schema(xp_db)
    conn = xp_db._require_conn()
    config.updated_at = utc_now_iso()
    async with xp_db._lock:
        await conn.execute(
            """
            INSERT INTO guild_rank_configs (
                guild_id, bronze_role_id, silver_role_id, gold_role_id,
                platinum_role_id, diamond_role_id, master_role_id, legend_role_id,
                leaderboard_channel_id, level_up_channel_id, setup_completed, updated_at
            ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(guild_id) DO UPDATE SET
                bronze_role_id = excluded.bronze_role_id,
                silver_role_id = excluded.silver_role_id,
                gold_role_id = excluded.gold_role_id,
                platinum_role_id = excluded.platinum_role_id,
                diamond_role_id = excluded.diamond_role_id,
                master_role_id = excluded.master_role_id,
                legend_role_id = excluded.legend_role_id,
                leaderboard_channel_id = excluded.leaderboard_channel_id,
                level_up_channel_id = excluded.level_up_channel_id,
                setup_completed = excluded.setup_completed,
                updated_at = excluded.updated_at
            """,
            (
                config.guild_id,
                config.bronze_role_id,
                config.silver_role_id,
                config.gold_role_id,
                config.platinum_role_id,
                config.diamond_role_id,
                config.master_role_id,
                config.legend_role_id,
                config.leaderboard_channel_id,
                config.level_up_channel_id,
                int(config.setup_completed),
                config.updated_at,
            ),
        )
        await conn.commit()


def _resolve_guild_channel(
    guild: discord.Guild,
    stored_id: int | None,
    fallback_name: str,
) -> discord.TextChannel | None:
    if stored_id is not None:
        ch = guild.get_channel(stored_id)
        if isinstance(ch, discord.TextChannel):
            return ch
    return discord.utils.get(guild.text_channels, name=fallback_name)


def _resolve_rank_role(
    guild: discord.Guild,
    config: GuildRankConfig,
    spec: RankRoleSpec,
) -> discord.Role | None:
    rid = config.get_role_id(spec.key)
    if rid is not None:
        role = guild.get_role(rid)
        if role is not None:
            return role
    return discord.utils.get(guild.roles, name=spec.display_name)


async def delete_guild_rank_config(xp_db: XPDatabase, guild_id: int) -> None:
    """Remove persisted rank role configuration and leaderboard message pointer for a guild."""
    await ensure_rank_config_schema(xp_db)
    conn = xp_db._require_conn()
    async with xp_db._lock:
        await conn.execute("DELETE FROM guild_rank_configs WHERE guild_id = ?", (guild_id,))
        await conn.execute("DELETE FROM leaderboard_messages WHERE guild_id = ?", (guild_id,))
        await conn.commit()


def _build_channel_overwrites(guild: discord.Guild, me: discord.Member) -> dict:
    """Build read-only overwrites containing only permissions the bot actually holds."""
    gp = me.guild_permissions
    is_admin = bool(getattr(gp, "administrator", False))

    def _can(perm: str) -> bool:
        return is_admin or bool(getattr(gp, perm, False))

    everyone_kwargs: dict[str, bool] = {}
    if _can("view_channel"):
        everyone_kwargs["view_channel"] = True
    if _can("send_messages"):
        everyone_kwargs["send_messages"] = False
    if _can("add_reactions"):
        everyone_kwargs["add_reactions"] = False
    if _can("create_public_threads"):
        everyone_kwargs["create_public_threads"] = False
    if _can("create_private_threads"):
        everyone_kwargs["create_private_threads"] = False
    if _can("send_messages_in_threads"):
        everyone_kwargs["send_messages_in_threads"] = False

    bot_kwargs: dict[str, bool] = {}
    for perm in (
        "view_channel",
        "send_messages",
        "embed_links",
        "read_message_history",
        "manage_messages",
    ):
        if _can(perm):
            bot_kwargs[perm] = True

    overwrites: dict = {}
    if everyone_kwargs:
        overwrites[guild.default_role] = discord.PermissionOverwrite(**everyone_kwargs)
    if bot_kwargs:
        overwrites[me] = discord.PermissionOverwrite(**bot_kwargs)
    return overwrites


async def _create_readonly_channel(
    guild: discord.Guild,
    me: discord.Member,
    *,
    name: str,
    topic: str,
    reason: str,
) -> tuple[discord.TextChannel, str | None]:
    """Create a read-only text channel, falling back cleanly if Discord rejects an overwrite."""
    safe_overwrites = _build_channel_overwrites(guild, me)
    try:
        ch = await guild.create_text_channel(
            name=name,
            overwrites=safe_overwrites,
            topic=topic,
            reason=reason,
        )
        return ch, None
    except discord.Forbidden as exc:
        logger.warning(
            "Overwrites rejected creating '%s' in guild %s (%s); retrying with minimal overwrites.",
            name,
            guild.id,
            exc,
        )

    minimal_overwrites = {
        guild.default_role: discord.PermissionOverwrite(send_messages=False),
        me: discord.PermissionOverwrite(view_channel=True, send_messages=True),
    }
    try:
        ch = await guild.create_text_channel(
            name=name,
            overwrites=minimal_overwrites,
            topic=topic,
            reason=reason,
        )
        return ch, "minimal overwrites applied"
    except discord.Forbidden as exc:
        logger.warning(
            "Minimal overwrites rejected creating '%s' in guild %s (%s); creating without overwrites.",
            name,
            guild.id,
            exc,
        )

    ch = await guild.create_text_channel(name=name, topic=topic, reason=reason)
    note = "created without overwrites — set @everyone Send Messages OFF manually if needed"
    try:
        await ch.set_permissions(guild.default_role, send_messages=False, reason=reason)
        note = "read-only applied"
    except (discord.Forbidden, discord.HTTPException):
        pass
    return ch, note


def _check_hierarchy_above(me: discord.Member, role: discord.Role) -> bool:
    """Return True if the bot's highest role sits strictly above `role`."""
    return me.top_role.position > role.position


async def send_rank_up_announcement(
    guild: discord.Guild,
    config: GuildRankConfig,
    member: discord.Member,
    old_spec: RankRoleSpec | None,
    new_spec: RankRoleSpec,
    new_level: int,
    total_xp: int,
) -> bool:
    """Post a clean rank-up announcement embed in the configured level-up channel."""
    channel = _resolve_guild_channel(guild, config.level_up_channel_id, LEVEL_UP_CHANNEL_NAME)
    if channel is None:
        return False

    me = guild.me
    if me is not None:
        perms = channel.permissions_for(me)
        if not perms.view_channel or not perms.send_messages or not perms.embed_links:
            logger.warning(
                "Cannot announce rank-up in '%s' (guild %s): missing send/embed permissions.",
                channel.name,
                guild.id,
            )
            return False

    transition = (
        f"**{old_spec.display_name}** → **{new_spec.display_name}**"
        if old_spec is not None
        else f"Unlocked **{new_spec.display_name}**"
    )
    embed = discord.Embed(
        title="🎉 Rank Up!",
        description=f"{member.mention} reached a new rank!\n{transition}",
        color=new_spec.color_int,
        timestamp=datetime.now(timezone.utc),
    )
    embed.set_thumbnail(url=member.display_avatar.url)
    embed.add_field(name="New Rank", value=f"**{new_spec.display_name}**", inline=True)
    embed.add_field(name="Level", value=f"**{new_level}**", inline=True)
    embed.add_field(name="Total XP", value=f"**{total_xp:,} XP**", inline=True)
    embed.set_footer(text="Keep claiming `tts daily` every day to climb higher!")

    try:
        await channel.send(embed=embed)
        return True
    except (discord.Forbidden, discord.HTTPException) as exc:
        logger.warning("Failed sending rank-up announcement in guild %s: %s", guild.id, exc)
        return False


async def sync_member_rank_role(
    guild: discord.Guild,
    member: discord.Member,
    level: int,
    xp_db: XPDatabase,
    *,
    total_xp: int = 0,
    old_level: int | None = None,
    announce_if_changed: bool = False,
) -> RoleSyncResult:
    """Ensure a member holds exactly the single rank role matching their current level.

    Never touches unrelated member roles and skips Discord API requests if already up to date.
    """
    if getattr(member, "bot", False):
        return RoleSyncResult(changed=False, skipped_reason="bot_member")

    config = await get_guild_rank_config(xp_db, guild.id)
    if config is None or not config.all_role_ids():
        return RoleSyncResult(changed=False, skipped_reason="not_configured")

    me = guild.me
    if me is None or not me.guild_permissions.manage_roles:
        logger.warning(
            "Cannot sync rank role for member %s in guild %s: missing 'Manage Roles'.",
            member.id,
            guild.id,
        )
        return RoleSyncResult(changed=False, error="missing_manage_roles")

    target_spec = get_rank_spec_for_level(level)
    target_role = _resolve_rank_role(guild, config, target_spec) if target_spec else None

    if target_spec is not None and target_role is None:
        logger.warning(
            "Rank role '%s' is missing in guild %s. Run /setup to restore it.",
            target_spec.display_name,
            guild.id,
        )
        return RoleSyncResult(changed=False, error=f"missing_role:{target_spec.key}")

    managed_role_ids = config.all_role_ids()
    # Include matching roles by name in case an admin recreated/reused one manually.
    for spec in RANK_ROLE_SPECS:
        r = _resolve_rank_role(guild, config, spec)
        if r is not None:
            managed_role_ids.add(r.id)

    member_roles = list(member.roles)
    member_role_ids = {r.id for r in member_roles}

    roles_to_remove = [
        r
        for r in member_roles
        if r.id in managed_role_ids and (target_role is None or r.id != target_role.id)
    ]
    needs_add = target_role is not None and target_role.id not in member_role_ids

    # Check hierarchy before making API calls.
    blocked_roles = [r for r in roles_to_remove if not _check_hierarchy_above(me, r)]
    if blocked_roles:
        logger.warning(
            "Hierarchy prevents removing role(s) %s from member %s in guild %s.",
            [r.name for r in blocked_roles],
            member.id,
            guild.id,
        )
        roles_to_remove = [r for r in roles_to_remove if _check_hierarchy_above(me, r)]

    if needs_add and target_role is not None and not _check_hierarchy_above(me, target_role):
        logger.warning(
            "Hierarchy prevents assigning '%s' to member %s in guild %s.",
            target_role.name,
            member.id,
            guild.id,
        )
        return RoleSyncResult(changed=False, error=f"hierarchy_blocked:{target_spec.key}")

    # Fast no-op: avoid unnecessary Discord API calls if already accurate.
    if not needs_add and not roles_to_remove:
        return RoleSyncResult(changed=False, skipped_reason="already_synced")

    removed_names: list[str] = []
    try:
        if roles_to_remove:
            await member.remove_roles(*roles_to_remove, reason="Automatic rank role update")
            removed_names = [r.name for r in roles_to_remove]
        if needs_add and target_role is not None:
            await member.add_roles(target_role, reason=f"Automatic rank role update (Level {level})")
    except discord.Forbidden as exc:
        logger.warning("Forbidden updating roles for %s in guild %s: %s", member.id, guild.id, exc)
        return RoleSyncResult(changed=False, error="forbidden")
    except discord.HTTPException as exc:
        logger.warning("HTTP error updating roles for %s in guild %s: %s", member.id, guild.id, exc)
        return RoleSyncResult(changed=False, error=str(exc))

    announced = False
    if announce_if_changed and target_spec is not None and old_level is not None:
        old_spec = get_rank_spec_for_level(old_level)
        if old_spec != target_spec:
            announced = await send_rank_up_announcement(
                guild,
                config,
                member,
                old_spec,
                target_spec,
                level,
                total_xp,
            )

    return RoleSyncResult(
        changed=True,
        assigned_role=target_role.name if (needs_add and target_role) else None,
        removed_roles=tuple(removed_names),
        announced=announced,
    )


def build_setup_embed(
    *,
    perm_lines: list[str],
    role_lines: list[str],
    channel_lines: list[str],
    config_lines: list[str],
    status_text: str,
    color: int,
) -> discord.Embed:
    """Render the live progress/summary embed for /setup."""
    embed = discord.Embed(
        title="🏆 RANKING SYSTEM SETUP",
        color=color,
        timestamp=datetime.now(timezone.utc),
    )
    embed.add_field(
        name="Permissions",
        value="\n".join(perm_lines) or "⏳ Checking...",
        inline=False,
    )
    embed.add_field(
        name="Rank Roles",
        value="\n".join(role_lines) or "⏳ Pending...",
        inline=False,
    )
    embed.add_field(
        name="Channels",
        value="\n".join(channel_lines) or "⏳ Pending...",
        inline=False,
    )
    embed.add_field(
        name="Configuration",
        value="\n".join(config_lines) or "⏳ Pending...",
        inline=False,
    )
    embed.set_footer(text=f"Status: {status_text}")
    return embed


async def run_guild_setup(
    guild: discord.Guild,
    invoker: discord.Member,
    xp_db: XPDatabase,
    *,
    progress_callback=None,
) -> tuple[discord.Embed, bool, GuildRankConfig | None]:
    """Execute idempotent /setup for a guild, returning (final_embed, success, config)."""
    perm_lines: list[str] = []
    role_lines: list[str] = []
    channel_lines: list[str] = []
    config_lines: list[str] = []
    failures: list[str] = []

    async def _push(status: str, color: int = 0x3498DB) -> discord.Embed:
        emb = build_setup_embed(
            perm_lines=perm_lines,
            role_lines=role_lines,
            channel_lines=channel_lines,
            config_lines=config_lines,
            status_text=status,
            color=color,
        )
        if progress_callback is not None:
            await progress_callback(emb)
        return emb

    # --- Step A: Permission Checks ---
    is_admin = bool(invoker.guild_permissions.administrator)
    me = guild.me
    has_manage_roles = bool(me and me.guild_permissions.manage_roles)
    has_manage_channels = bool(me and me.guild_permissions.manage_channels)

    perm_lines.append(
        "✅ Administrator verified" if is_admin else "❌ Administrator permission required"
    )
    perm_lines.append(
        "✅ Manage Roles verified" if has_manage_roles else "❌ Bot is missing Manage Roles"
    )
    perm_lines.append(
        "✅ Manage Channels verified" if has_manage_channels else "❌ Bot is missing Manage Channels"
    )

    if not is_admin:
        failures.append("Invoker lacks Administrator permission")
    if not has_manage_roles:
        failures.append("Bot lacks Manage Roles permission")
    if not has_manage_channels:
        failures.append("Bot lacks Manage Channels permission")

    if failures:
        final = await _push(f"Failed — {'; '.join(failures)}", color=0xE74C3C)
        return final, False, None

    assert me is not None
    config = await get_guild_rank_config(xp_db, guild.id) or GuildRankConfig(guild_id=guild.id)

    # Check hierarchy against any already-existing matching rank roles before creating more.
    hierarchy_ok = True
    for spec in RANK_ROLE_SPECS:
        existing_role = _resolve_rank_role(guild, config, spec)
        if existing_role is not None and not _check_hierarchy_above(me, existing_role):
            hierarchy_ok = False
            failures.append(
                f"Bot highest role must be above '{existing_role.name}'"
            )

    perm_lines.append(
        "✅ Role hierarchy verified"
        if hierarchy_ok
        else "❌ Bot role is below one or more existing rank roles"
    )
    await _push("Setting up rank roles...")

    # --- Step B: Create or Reuse 7 Rank Roles ---
    for spec in RANK_ROLE_SPECS:
        existing_role = _resolve_rank_role(guild, config, spec)
        if existing_role is not None:
            config.set_role_id(spec.key, existing_role.id)
            if _check_hierarchy_above(me, existing_role):
                role_lines.append(f"✅ {spec.display_name} *(reused)*")
            else:
                role_lines.append(f"❌ {spec.display_name} *(above bot's highest role)*")
            continue

        try:
            created_role = await guild.create_role(
                name=spec.display_name,
                color=discord.Color(spec.color_int),
                permissions=discord.Permissions.none(),
                hoist=False,
                mentionable=False,
                reason="Automatic Rank Role System /setup",
            )
            config.set_role_id(spec.key, created_role.id)
            if _check_hierarchy_above(me, created_role):
                role_lines.append(f"✅ {spec.display_name} *(created)*")
            else:
                role_lines.append(f"❌ {spec.display_name} *(created above bot role — move bot role higher)*")
                failures.append(f"Bot role is below '{created_role.name}'")
        except discord.Forbidden:
            role_lines.append(f"❌ {spec.display_name} *(Forbidden: check Manage Roles)*")
            failures.append(f"Forbidden creating role '{spec.display_name}'")
        except discord.HTTPException as exc:
            role_lines.append(f"❌ {spec.display_name} *(Error: {exc})*")
            failures.append(f"HTTP error creating role '{spec.display_name}': {exc}")

    # Persist partial progress immediately so re-running /setup resumes safely.
    await save_guild_rank_config(xp_db, config)
    await _push("Setting up channels...")

    # --- Step C: Create or Reuse Channels ---
    lb_ch = _resolve_guild_channel(guild, config.leaderboard_channel_id, LEADERBOARD_CHANNEL_NAME)
    if lb_ch is not None:
        config.leaderboard_channel_id = lb_ch.id
        channel_lines.append(f"✅ Leaderboard reused ({lb_ch.mention})")
    else:
        try:
            lb_ch, note = await _create_readonly_channel(
                guild,
                me,
                name=LEADERBOARD_CHANNEL_NAME,
                topic="Live TTS Daily XP Leaderboard (Weekly • Monthly • All-Time). Send `tts daily` in chat to earn 20 XP/day!",
                reason="Automatic Rank Role System /setup",
            )
            config.leaderboard_channel_id = lb_ch.id
            suffix = f" *({note})*" if note else ""
            channel_lines.append(f"✅ Leaderboard created ({lb_ch.mention}){suffix}")
        except discord.Forbidden as exc:
            detail = exc.text or "Missing Manage Channels"
            channel_lines.append(f"❌ {LEADERBOARD_CHANNEL_NAME} *(Forbidden: {detail})*")
            failures.append(f"Forbidden creating '{LEADERBOARD_CHANNEL_NAME}': {detail}")
        except discord.HTTPException as exc:
            channel_lines.append(f"❌ {LEADERBOARD_CHANNEL_NAME} *(Error: {exc})*")
            failures.append(f"Error creating '{LEADERBOARD_CHANNEL_NAME}': {exc}")

    lvl_ch = _resolve_guild_channel(guild, config.level_up_channel_id, LEVEL_UP_CHANNEL_NAME)
    if lvl_ch is not None:
        config.level_up_channel_id = lvl_ch.id
        channel_lines.append(f"✅ Level-up channel reused ({lvl_ch.mention})")
    else:
        try:
            lvl_ch, note = await _create_readonly_channel(
                guild,
                me,
                name=LEVEL_UP_CHANNEL_NAME,
                topic="Automatic rank-up announcements for the TTS Daily XP system.",
                reason="Automatic Rank Role System /setup",
            )
            config.level_up_channel_id = lvl_ch.id
            suffix = f" *({note})*" if note else ""
            channel_lines.append(f"✅ Level-up channel created ({lvl_ch.mention}){suffix}")
        except discord.Forbidden as exc:
            detail = exc.text or "Missing Manage Channels"
            channel_lines.append(f"❌ {LEVEL_UP_CHANNEL_NAME} *(Forbidden: {detail})*")
            failures.append(f"Forbidden creating '{LEVEL_UP_CHANNEL_NAME}': {detail}")
        except discord.HTTPException as exc:
            channel_lines.append(f"❌ {LEVEL_UP_CHANNEL_NAME} *(Error: {exc})*")
            failures.append(f"Error creating '{LEVEL_UP_CHANNEL_NAME}': {exc}")

    # --- Step D: Persist Configuration ---
    all_roles_ready = all(config.get_role_id(s.key) is not None for s in RANK_ROLE_SPECS)
    success = (
        not failures
        and all_roles_ready
        and config.leaderboard_channel_id is not None
        and config.level_up_channel_id is not None
    )
    config.setup_completed = success
    await save_guild_rank_config(xp_db, config)

    config_lines.append("✅ IDs saved")
    config_lines.append(
        "✅ Role automation enabled"
        if success
        else "⚠️ Partial configuration saved — fix errors above and re-run /setup"
    )

    if success:
        final = await _push("Successfully configured!", color=0x2ECC71)
    else:
        final = await _push(f"Completed with issues ({len(failures)} error(s))", color=0xE67E22)
    return final, success, config


async def run_guild_desetup(
    guild: discord.Guild,
    invoker: discord.Member,
    xp_db: XPDatabase,
) -> tuple[discord.Embed, bool]:
    """Safely remove rank roles & setup channels created by /setup (preserves XP history)."""
    perm_lines: list[str] = []
    role_lines: list[str] = []
    channel_lines: list[str] = []
    config_lines: list[str] = []
    failures: list[str] = []

    is_admin = bool(invoker.guild_permissions.administrator)
    perm_lines.append(
        "✅ Administrator verified" if is_admin else "❌ Administrator permission required"
    )
    if not is_admin:
        emb = build_setup_embed(
            perm_lines=perm_lines,
            role_lines=["—"],
            channel_lines=["—"],
            config_lines=["—"],
            status_text="Failed — Administrator permission required",
            color=0xE74C3C,
        )
        emb.title = "🗑️ RANKING SYSTEM DESETUP"
        return emb, False

    config = await get_guild_rank_config(xp_db, guild.id)
    if config is None:
        config = GuildRankConfig(guild_id=guild.id)

    me = guild.me

    # Delete ONLY the managed rank roles (by stored ID or exact rank role name).
    for spec in RANK_ROLE_SPECS:
        role = _resolve_rank_role(guild, config, spec)
        if role is None:
            role_lines.append(f"➖ {spec.display_name} *(not found)*")
            continue
        if me is not None and not _check_hierarchy_above(me, role):
            role_lines.append(f"❌ {spec.display_name} *(above bot's highest role)*")
            failures.append(f"Hierarchy prevents deleting '{role.name}'")
            continue
        try:
            await role.delete(reason="Automatic Rank Role System /desetup")
            role_lines.append(f"🗑️ {spec.display_name} *(deleted)*")
        except discord.NotFound:
            role_lines.append(f"➖ {spec.display_name} *(already deleted)*")
        except discord.Forbidden as exc:
            detail = exc.text or "Missing Manage Roles"
            role_lines.append(f"❌ {spec.display_name} *(Forbidden: {detail})*")
            failures.append(f"Forbidden deleting '{role.name}': {detail}")
        except discord.HTTPException as exc:
            role_lines.append(f"❌ {spec.display_name} *(Error: {exc})*")
            failures.append(f"Error deleting '{role.name}': {exc}")

    # Delete ONLY the managed setup channels (🏆・leaderboard & 📢・level-up).
    for label, stored_id, fallback_name in (
        ("Leaderboard", config.leaderboard_channel_id, LEADERBOARD_CHANNEL_NAME),
        ("Level-up channel", config.level_up_channel_id, LEVEL_UP_CHANNEL_NAME),
    ):
        ch = _resolve_guild_channel(guild, stored_id, fallback_name)
        if ch is None:
            channel_lines.append(f"➖ {fallback_name} *(not found)*")
            continue
        try:
            await ch.delete(reason="Automatic Rank Role System /desetup")
            channel_lines.append(f"🗑️ {label} (`{fallback_name}`) *(deleted)*")
        except discord.NotFound:
            channel_lines.append(f"➖ {fallback_name} *(already deleted)*")
        except discord.Forbidden as exc:
            detail = exc.text or "Missing Manage Channels"
            channel_lines.append(f"❌ {fallback_name} *(Forbidden: {detail})*")
            failures.append(f"Forbidden deleting '{fallback_name}': {detail}")
        except discord.HTTPException as exc:
            channel_lines.append(f"❌ {fallback_name} *(Error: {exc})*")
            failures.append(f"Error deleting '{fallback_name}': {exc}")

    await delete_guild_rank_config(xp_db, guild.id)
    config_lines.append("✅ Setup configuration cleared")
    config_lines.append("ℹ️ User XP, levels & claim history preserved")

    success = not failures
    embed = build_setup_embed(
        perm_lines=perm_lines,
        role_lines=role_lines,
        channel_lines=channel_lines,
        config_lines=config_lines,
        status_text=(
            "Desetup complete! Run /setup anytime to re-enable."
            if success
            else f"Desetup completed with {len(failures)} warning(s)."
        ),
        color=0x2ECC71 if success else 0xE67E22,
    )
    embed.title = "🗑️ RANKING SYSTEM DESETUP"
    return embed, success
