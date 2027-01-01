"""Simple Google TTS (gTTS) Discord Voice Bot."""

from __future__ import annotations

import argparse
import asyncio
import logging
import os
import re
import shutil
import sys
import tempfile
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path
from typing import Literal

import discord
from discord import app_commands
from discord.ext import commands
from dotenv import load_dotenv
from gtts import gTTS

from rank_roles import (
    ensure_rank_config_schema,
    run_guild_desetup,
    run_guild_setup,
    sync_member_rank_role,
)
from xp_system import (
    CHAT_XP_COOLDOWN_SECONDS,
    CHAT_XP_REWARD,
    LEADERBOARD_CHANNEL_NAME,
    LeaderboardView,
    XPDatabase,
    build_period_embed,
    build_profile_embed,
    build_rank_embed,
    update_guild_leaderboard_message,
)

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s | %(levelname)-8s | %(name)s | %(message)s",
    datefmt="%Y-%m-%d %H:%M:%S",
)
logging.getLogger("discord").setLevel(logging.WARNING)
logging.getLogger("discord.voice_state").setLevel(logging.INFO)
logging.getLogger("discord.player").setLevel(logging.INFO)
logging.getLogger("discord.ui.view").setLevel(logging.INFO)
logger = logging.getLogger("google_tts_bot")

_CUSTOM_EMOJI_RE = re.compile(r"<a?:[A-Za-z0-9_~]+:\d+>")
_USER_MENTION_RE = re.compile(r"<@!?(\d+)>")
_ROLE_MENTION_RE = re.compile(r"<@&(\d+)>")
_CHANNEL_MENTION_RE = re.compile(r"<#(\d+)>")
_URL_RE = re.compile(r"https?://\S+|www\.\S+", re.IGNORECASE)
_CODE_BLOCK_RE = re.compile(r"```[\s\S]*?```")
_INLINE_CODE_RE = re.compile(r"`([^`]+)`")
_MARKDOWN_RE = re.compile(r"(\*\*\*|\*\*|\*|__|~~|\|\|)")
_WHITESPACE_RE = re.compile(r"\s+")
_COMMAND_PREFIX_RE = re.compile(r"^[/!?.][A-Za-z0-9_-]+(?:\s|$)")
_DEVANAGARI_RE = re.compile(r"[\u0900-\u097F]")
_LATIN_WORD_RE = re.compile(r"[A-Za-z']+")

_HINGLISH_MARKERS = frozenset(
    {
        "aaj", "aap", "abhi", "acha", "accha", "agar", "aur", "baat", "bahut",
        "batao", "bhai", "bhi", "chalo", "de", "dekh", "dekho", "gaya", "haan",
        "hai", "hain", "he", "ho", "hoga", "hum", "hu", "hoon", "jao", "jaldi",
        "ka", "kab", "kahan", "kaise", "kese", "kal", "kar", "karo", "kaun",
        "ke", "ki", "ko", "kuch", "kya", "kyu", "kyun", "lekin", "main", "mai",
        "me", "mein", "mera", "meri", "mere", "mat", "mujhe", "nahi", "nhi",
        "nam", "naam", "par", "pe", "pata", "phir", "raha", "rahi", "rahe",
        "ruko", "sab", "sahi", "se", "sun", "suno", "tera", "teri", "tere",
        "tha", "thi", "the", "theek", "thik", "to", "toh", "tu", "tum", "yaar",
        "ye", "yeh", "woh", "wo", "kr", "kro", "krna", "yr",
    }
)


def detect_ffmpeg_path(configured: str | None = None) -> str:
    """Resolve FFmpeg path from env, PATH, or common Windows install locations."""
    if configured and configured.strip():
        candidate = configured.strip()
        if Path(candidate).exists() or shutil.which(candidate):
            return candidate
    found = shutil.which("ffmpeg")
    if found:
        return found
    for candidate in (
        r"C:\ffmpeg\bin\ffmpeg.exe",
        r"C:\Program Files\ffmpeg\bin\ffmpeg.exe",
        r"C:\Program Files\Softdeluxe\Free Download Manager\ffmpeg.exe",
    ):
        if Path(candidate).exists():
            return candidate
    return "ffmpeg"


def _is_emoji_char(ch: str) -> bool:
    code = ord(ch)
    if ch in {"\u200d", "\ufe0e", "\ufe0f", "\u20e3"}:
        return True
    if 0x1F1E0 <= code <= 0x1FAFF or 0x2600 <= code <= 0x27BF or 0x2300 <= code <= 0x23FF:
        return True
    return unicodedata.category(ch) == "So"


def clean_display_name(raw_name: str) -> str:
    """Strip emojis and excessive symbols from a Discord display name for TTS."""
    name = _CUSTOM_EMOJI_RE.sub(" ", raw_name or "")
    name = "".join(" " if _is_emoji_char(ch) else ch for ch in name)
    name = re.sub(r"[^\w\s.\-']", " ", name, flags=re.UNICODE)
    name = _WHITESPACE_RE.sub(" ", name).strip(" .-_")
    return name or "Someone"


OWNER_USER_IDS = frozenset({1456024582451367987, 870265376448065536})
OWNER_JOIN_ANNOUNCEMENT = "BlueNugget Owner of this bot has joined the voice chat."
CUSTOM_USER_JOIN_ANNOUNCEMENTS: dict[int, str] = {
    **{uid: OWNER_JOIN_ANNOUNCEMENT for uid in OWNER_USER_IDS},
    1111215585414623283: "happy birthday anu bhai",
}


def format_join_announcement(author_name: str) -> str:
    """Format the voice-channel join announcement."""
    return f"{clean_display_name(author_name)} joined the channel"


def format_leave_announcement(author_name: str) -> str:
    """Format the voice-channel leave announcement."""
    return f"{clean_display_name(author_name)} left the channel"


def format_chat_message(author_name: str, text: str) -> str:
    """Format a chat message with the speaker's name prefix."""
    return f"{clean_display_name(author_name)} said {text}"


_WORD_REPLACEMENTS: dict[str, str] = {
    "ok": "okay",
    "kk": "okay",
}
_WORD_REPLACE_RE = re.compile(r"\b(ok|kk)\b", re.IGNORECASE)


def normalize_shortcuts(text: str) -> str:
    """Expand short chat tokens like 'ok' and 'kk' into speakable words."""
    return _WORD_REPLACE_RE.sub(lambda m: _WORD_REPLACEMENTS[m.group(0).lower()], text)


def clean_message_text(message: discord.Message) -> str:
    """Clean Discord markup, mentions, URLs, and emojis into speakable text."""
    text = message.content or ""
    if not text.strip():
        return ""
    if not text.strip().startswith("..") and _COMMAND_PREFIX_RE.match(text.strip()):
        return ""

    mention_names = {u.id: u.display_name for u in getattr(message, "mentions", [])}
    channel_names = {c.id: c.name for c in getattr(message, "channel_mentions", [])}
    role_names = {r.id: r.name for r in getattr(message, "role_mentions", [])}

    text = _CODE_BLOCK_RE.sub(" ", text)
    text = _CUSTOM_EMOJI_RE.sub(" ", text)
    text = _USER_MENTION_RE.sub(lambda m: mention_names.get(int(m.group(1)), ""), text)
    text = _CHANNEL_MENTION_RE.sub(lambda m: channel_names.get(int(m.group(1)), ""), text)
    text = _ROLE_MENTION_RE.sub(lambda m: role_names.get(int(m.group(1)), ""), text)
    text = _URL_RE.sub(" ", text)
    text = _INLINE_CODE_RE.sub(r"\1", text)
    text = _MARKDOWN_RE.sub("", text)
    text = "".join(" " if _is_emoji_char(ch) else ch for ch in text)
    text = _WHITESPACE_RE.sub(" ", text).strip()

    if not text or not any(ch.isalnum() for ch in text):
        return ""
    return normalize_shortcuts(text)


def resolve_tts_lang(text: str, configured_lang: str) -> str:
    """Choose Google TTS language ('hi' or 'en') from config or message text."""
    if configured_lang in {"hi", "en"}:
        return configured_lang
    if _DEVANAGARI_RE.search(text):
        return "hi"
    words = [w.lower().strip("'") for w in _LATIN_WORD_RE.findall(text)]
    if any(w in _HINGLISH_MARKERS for w in words):
        return "hi"
    return "en"


def synthesize_gtts_to_file(text: str, lang: str, tld: str, out_path: Path) -> None:
    """Synthesize speech to an MP3 file using Google TTS (gTTS)."""
    tts = gTTS(text=text, lang=lang, tld=tld, slow=False)
    tts.save(str(out_path))


@dataclass(slots=True)
class GuildTTSState:
    enabled: bool = True
    lang: str = "hi"
    extra_channel_id: int | None = None
    target_vc_id: int | None = None
    queue: asyncio.Queue[tuple[discord.Guild, str, str]] = field(default_factory=asyncio.Queue)
    worker_task: asyncio.Task[None] | None = None
    playback_done: asyncio.Event | None = None


class GoogleTTSBot(commands.Bot):
    """Lightweight Discord bot that reads messages aloud using Google TTS (gTTS)."""

    def __init__(
        self,
        *,
        default_lang: str = "hi",
        default_tld: str = "co.in",
        max_length: int = 300,
        ffmpeg_path: str = "ffmpeg",
        xp_db_path: Path | None = None,
        enable_members_intent: bool = False,
        xp_per_message: int = CHAT_XP_REWARD,
        xp_cooldown_seconds: float = CHAT_XP_COOLDOWN_SECONDS,
    ) -> None:
        intents = discord.Intents.default()
        intents.message_content = True
        intents.voice_states = True
        intents.guilds = True
        if enable_members_intent:
            intents.members = True
        super().__init__(command_prefix=commands.when_mentioned, intents=intents, help_command=None)

        self.default_lang = default_lang if default_lang in {"hi", "en", "auto"} else "hi"
        self.default_tld = default_tld
        self.max_length = max_length
        self.ffmpeg_path = ffmpeg_path
        self.xp_per_message = max(1, int(xp_per_message))
        self.xp_cooldown_seconds = max(0.0, float(xp_cooldown_seconds))
        self.states: dict[int, GuildTTSState] = {}
        default_db = Path(__file__).resolve().parent / "data" / "tts_xp.db"
        self.xp_db = XPDatabase(xp_db_path or default_db)
        self.leaderboard_view = LeaderboardView(self.xp_db, self)
        self._rollover_task: asyncio.Task[None] | None = None
        self._register_commands()

    def get_state(self, guild_id: int) -> GuildTTSState:
        state = self.states.get(guild_id)
        if state is None:
            state = GuildTTSState(lang=self.default_lang)
            self.states[guild_id] = state
        return state

    def _ensure_worker(self, guild_id: int) -> None:
        state = self.get_state(guild_id)
        if state.worker_task is None or state.worker_task.done():
            state.worker_task = asyncio.create_task(
                self._queue_worker(guild_id),
                name=f"gtts-worker-{guild_id}",
            )

    async def _queue_worker(self, guild_id: int) -> None:
        state = self.get_state(guild_id)
        while True:
            guild, text, lang = await state.queue.get()
            tmp_path: Path | None = None
            try:
                vc = guild.voice_client
                if not isinstance(vc, discord.VoiceClient) or not vc.is_connected():
                    if state.target_vc_id is None:
                        continue
                    channel = guild.get_channel(state.target_vc_id)
                    if not isinstance(channel, (discord.VoiceChannel, discord.StageChannel)):
                        continue
                    vc = await channel.connect(timeout=15.0, reconnect=True)

                if not discord.opus.is_loaded():
                    discord.opus._load_default()

                conn = getattr(vc, "_connection", None)
                if conn is not None and getattr(conn, "dave_protocol_version", 0) != 0:
                    for _ in range(20):
                        if getattr(conn, "can_encrypt", False):
                            break
                        await asyncio.sleep(0.1)

                with tempfile.NamedTemporaryFile(suffix=".mp3", delete=False) as tf:
                    tmp_path = Path(tf.name)

                await asyncio.to_thread(synthesize_gtts_to_file, text, lang, self.default_tld, tmp_path)

                if vc.is_playing() or vc.is_paused():
                    vc.stop()
                    await asyncio.sleep(0.05)

                loop = asyncio.get_running_loop()
                done = asyncio.Event()
                state.playback_done = done

                def _after(err: Exception | None) -> None:
                    if err:
                        logger.error("Playback error in guild %s: %s", guild.id, err)
                    loop.call_soon_threadsafe(done.set)

                source = discord.FFmpegPCMAudio(
                    source=str(tmp_path),
                    executable=self.ffmpeg_path,
                    before_options="-nostdin",
                    options="-vn",
                )
                vc.play(discord.PCMVolumeTransformer(source, volume=1.0), after=_after)
                await done.wait()
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.exception("TTS queue error in guild %s: %s", guild_id, exc)
            finally:
                state.playback_done = None
                state.queue.task_done()
                if tmp_path is not None:
                    try:
                        tmp_path.unlink(missing_ok=True)
                    except OSError:
                        pass

    def _register_commands(self) -> None:
        @self.tree.command(name="join", description="Join your current voice channel.")
        @app_commands.describe(channel="Optional voice channel to join.")
        @app_commands.guild_only()
        async def join_cmd(
            interaction: discord.Interaction,
            channel: app_commands.AppCommandChannel | None = None,
        ) -> None:
            assert interaction.guild is not None
            assert isinstance(interaction.user, discord.Member)

            target: discord.VoiceChannel | discord.StageChannel | None = None
            if channel is not None:
                resolved = interaction.guild.get_channel(channel.id)
                if resolved is None:
                    try:
                        resolved = await interaction.guild.fetch_channel(channel.id)
                    except discord.HTTPException:
                        resolved = None
                if not isinstance(resolved, (discord.VoiceChannel, discord.StageChannel)):
                    await interaction.response.send_message(
                        "❌ Valid Voice/Stage channel select karo (aur check karo ki bot ke paas **View Channel** permission ho).",
                        ephemeral=True,
                    )
                    return
                target = resolved
            else:
                vs = interaction.user.voice
                if vs is None or vs.channel is None:
                    try:
                        vs = await interaction.user.fetch_voice()
                    except discord.HTTPException:
                        vs = None
                if vs is None or vs.channel is None:
                    await interaction.response.send_message(
                        "Pehle kisi Voice Channel me join karo, ya `/join channel:#VC` use karo.",
                        ephemeral=True,
                    )
                    return
                target = vs.channel

            await interaction.response.defer()
            vc = interaction.guild.voice_client
            if isinstance(vc, discord.VoiceClient) and vc.is_connected():
                if vc.channel and vc.channel.id != target.id:
                    await vc.move_to(target)
            else:
                await target.connect(timeout=15.0, reconnect=True)

            state = self.get_state(interaction.guild.id)
            state.target_vc_id = target.id
            await interaction.followup.send(
                "Now you can use TTS - This TTS Bot is created by bluenugget"
            )
            if state.enabled:
                self._ensure_worker(interaction.guild.id)
                await state.queue.put(
                    (interaction.guild, "This bot is created by bluenugget", "en")
                )

        @self.tree.command(name="leave", description="Leave the voice channel.")
        @app_commands.guild_only()
        async def leave_cmd(interaction: discord.Interaction) -> None:
            assert interaction.guild is not None
            state = self.get_state(interaction.guild.id)
            state.target_vc_id = None
            while not state.queue.empty():
                state.queue.get_nowait()
                state.queue.task_done()
            if state.playback_done is not None:
                state.playback_done.set()

            vc = interaction.guild.voice_client
            if isinstance(vc, discord.VoiceClient):
                if vc.is_playing() or vc.is_paused():
                    vc.stop()
                await vc.disconnect(force=True)
                await interaction.response.send_message("Voice channel se leave kar diya.")
            else:
                await interaction.response.send_message("Main kisi voice channel me nahi hoon.", ephemeral=True)

        @self.tree.command(name="setchannel", description="Set an extra text/voice channel for TTS.")
        @app_commands.describe(channel="Channel to monitor (defaults to current channel).")
        @app_commands.guild_only()
        async def setchannel_cmd(
            interaction: discord.Interaction,
            channel: discord.TextChannel | discord.VoiceChannel | discord.StageChannel | None = None,
        ) -> None:
            assert interaction.guild is not None
            target = channel or interaction.channel
            if not isinstance(target, (discord.TextChannel, discord.VoiceChannel, discord.StageChannel)):
                await interaction.response.send_message("Valid server channel select karo.", ephemeral=True)
                return
            state = self.get_state(interaction.guild.id)
            state.extra_channel_id = target.id
            await interaction.response.send_message(f"Monitored TTS channel set to {target.mention}.")

        @self.tree.command(name="tts", description="Enable or disable automatic TTS.")
        @app_commands.describe(mode="Turn automatic TTS on or off.")
        @app_commands.guild_only()
        async def tts_cmd(
            interaction: discord.Interaction,
            mode: Literal["on", "off"],
        ) -> None:
            assert interaction.guild is not None
            state = self.get_state(interaction.guild.id)
            state.enabled = mode == "on"
            await interaction.response.send_message(
                f"Google TTS is now **{'ON' if state.enabled else 'OFF'}**."
            )

        @self.tree.command(name="lang", description="Choose Google TTS language.")
        @app_commands.describe(language="Hindi (hi), Indian English (en), or Auto-detect (auto).")
        @app_commands.guild_only()
        async def lang_cmd(
            interaction: discord.Interaction,
            language: Literal["hi", "en", "auto"],
        ) -> None:
            assert interaction.guild is not None
            state = self.get_state(interaction.guild.id)
            state.lang = language
            labels = {"hi": "Hindi (hi)", "en": "English Indian (en)", "auto": "Auto (hi/en)"}
            await interaction.response.send_message(f"TTS language set to **{labels[language]}**.")

        @self.tree.command(name="pause", description="Pause current playback.")
        @app_commands.guild_only()
        async def pause_cmd(interaction: discord.Interaction) -> None:
            assert interaction.guild is not None
            vc = interaction.guild.voice_client
            if isinstance(vc, discord.VoiceClient) and vc.is_playing():
                vc.pause()
                await interaction.response.send_message("Paused.")
            else:
                await interaction.response.send_message("Kuch play nahi ho raha.", ephemeral=True)

        @self.tree.command(name="resume", description="Resume paused playback.")
        @app_commands.guild_only()
        async def resume_cmd(interaction: discord.Interaction) -> None:
            assert interaction.guild is not None
            vc = interaction.guild.voice_client
            if isinstance(vc, discord.VoiceClient) and vc.is_paused():
                vc.resume()
                await interaction.response.send_message("Resumed.")
            else:
                await interaction.response.send_message("Playback paused nahi hai.", ephemeral=True)

        @self.tree.command(name="skip", description="Skip the current message.")
        @app_commands.guild_only()
        async def skip_cmd(interaction: discord.Interaction) -> None:
            assert interaction.guild is not None
            state = self.get_state(interaction.guild.id)
            vc = interaction.guild.voice_client
            if isinstance(vc, discord.VoiceClient) and (vc.is_playing() or vc.is_paused()):
                vc.stop()
                if state.playback_done is not None:
                    state.playback_done.set()
                await interaction.response.send_message("Skipped.")
            else:
                await interaction.response.send_message("Skip karne ke liye kuch play nahi ho raha.", ephemeral=True)

        @self.tree.command(name="clear", description="Clear pending TTS messages.")
        @app_commands.guild_only()
        async def clear_cmd(interaction: discord.Interaction) -> None:
            assert interaction.guild is not None
            state = self.get_state(interaction.guild.id)
            count = 0
            while not state.queue.empty():
                state.queue.get_nowait()
                state.queue.task_done()
                count += 1
            await interaction.response.send_message(f"Cleared {count} pending message(s).")

        @self.tree.command(name="help", description="Show all bot commands and how to use them.")
        @app_commands.guild_only()
        async def help_cmd(interaction: discord.Interaction) -> None:
            embed = discord.Embed(
                title="📖 NEXA TTS — Help & Commands",
                description=(
                    "Simple **Google TTS** voice bot + **Daily XP Leaderboard & Rank Roles**.\n"
                    "This TTS Bot is created by **bluenugget**."
                ),
                color=0x5865F2,
            )
            embed.add_field(
                name="🔊 Voice & TTS Commands",
                value=(
                    "`/join [channel]` — Join your VC (auto-reads VC chat & join/leave)\n"
                    "`/leave` — Disconnect and clear queue\n"
                    "`/setchannel [channel]` — Add an extra text/voice channel for TTS\n"
                    "`/tts <on|off>` — Enable or disable automatic TTS\n"
                    "`/lang <hi|en|auto>` — Switch Hindi, Indian English, or Auto\n"
                    "`/welcome set|remove|whitelist` — Custom VC join welcome messages\n"
                    "`/pause` • `/resume` • `/skip` • `/clear` • `/status` • `/serverinfo`"
                ),
                inline=False,
            )
            embed.add_field(
                name="🏆 XP & Leaderboard",
                value=(
                    f"**Automatic XP** — Chat in any channel to earn **{self.xp_per_message} XP** per message ({int(self.xp_cooldown_seconds)}s cooldown)\n"
                    "`/rank [user]` — View XP, level, rank tier & progress bar\n"
                    "`/profile [user]` — View lifetime & period XP stats\n"
                    "`/leaderboard weekly` — Weekly Top 10 (resets Monday `00:00 IST`)\n"
                    "`/leaderboard monthly` — Monthly Top 10 (resets 1st `00:00 IST`)\n"
                    "`/leaderboard alltime` — All-Time Top 10 (never resets)"
                ),
                inline=False,
            )
            embed.add_field(
                name="⚙️ Admin Setup",
                value=(
                    "`/setup` — Auto-creates the 7 rank roles (`🥉 Bronze` → `🌟 Legend`), "
                    "`🏆・leaderboard`, and `📢・level-up` channels *(Admin only)*\n"
                    "`/desetup` — Removes the 7 rank roles & setup channels (keeps XP history) *(Admin only)*\n"
                    "`/automassage add|remove|list` — Auto-reply in DM & chat when a trigger word like `ip` is sent *(Admin only)*"
                ),
                inline=False,
            )
            embed.set_footer(text="Shortcuts: ok / kk → okay • Level Formula: 100 × Level²")
            await interaction.response.send_message(embed=embed)

        @self.tree.command(name="serverinfo", description="Show server information and bot stats.")
        @app_commands.guild_only()
        async def serverinfo_cmd(interaction: discord.Interaction) -> None:
            from datetime import datetime, timezone

            assert interaction.guild is not None
            guild = interaction.guild
            created_ts = int(guild.created_at.timestamp())
            owner_text = f"<@{guild.owner_id}>" if guild.owner_id else "Unknown"
            verify_label = str(guild.verification_level).replace("_", " ")

            embed = discord.Embed(
                title="📊 Server Information",
                description=guild.description or "No description set.",
                color=0x20D9C4,
                timestamp=datetime.now(timezone.utc),
            )
            embed.set_author(
                name=guild.name,
                icon_url=guild.icon.url if guild.icon else None,
            )
            if guild.icon:
                embed.set_thumbnail(url=guild.icon.url)

            embed.add_field(
                name="📜 General Info",
                value=(
                    f"**Name:** {guild.name}\n"
                    f"**Server ID:** {guild.id}\n"
                    f"**Owner:** {owner_text}\n"
                    f"**Created:** <t:{created_ts}:R> • <t:{created_ts}:f>"
                ),
                inline=False,
            )
            embed.add_field(
                name="👥 Members & Roles",
                value=(
                    f"**Members:** {guild.member_count or 0:,}\n"
                    f"**Roles:** {len(guild.roles)}\n"
                    f"**Verification Level:** {verify_label}"
                ),
                inline=True,
            )
            embed.add_field(
                name="💎 Boost Status",
                value=(
                    f"**Level:** {guild.premium_tier}\n"
                    f"**Boosts:** {guild.premium_subscription_count or 0}\n"
                    f"**AFK Timeout:** {guild.afk_timeout} sec"
                ),
                inline=True,
            )
            embed.add_field(
                name="📁 Channels",
                value=(
                    f"**Text:** {len(guild.text_channels)}\n"
                    f"**Voice:** {len(guild.voice_channels)}\n"
                    f"**Categories:** {len(guild.categories)}"
                ),
                inline=False,
            )
            embed.set_footer(
                text=f"Requested by {interaction.user.name}",
                icon_url=interaction.user.display_avatar.url,
            )
            await interaction.response.send_message(embed=embed)

        @self.tree.command(name="status", description="Show Google TTS bot status.")
        @app_commands.guild_only()
        async def status_cmd(interaction: discord.Interaction) -> None:
            assert interaction.guild is not None
            state = self.get_state(interaction.guild.id)
            vc = interaction.guild.voice_client
            vc_name = vc.channel.name if isinstance(vc, discord.VoiceClient) and vc.is_connected() and vc.channel else "Disconnected"
            extra = f"<#{state.extra_channel_id}>" if state.extra_channel_id else "None"
            await interaction.response.send_message(
                f"**Google TTS Status**\n"
                f"• Voice: **{vc_name}**\n"
                f"• Auto TTS: **{'ON' if state.enabled else 'OFF'}**\n"
                f"• Language: **{state.lang}** (tld: `{self.default_tld}`)\n"
                f"• Extra Channel: {extra}\n"
                f"• Queued: **{state.queue.qsize()}**"
            )

        @self.tree.command(name="rank", description="Show XP, level, rank tier, and progress.")
        @app_commands.describe(user="Optional member to inspect (defaults to you).")
        @app_commands.guild_only()
        async def rank_cmd(
            interaction: discord.Interaction,
            user: discord.Member | None = None,
        ) -> None:
            target = user or interaction.user
            gid = interaction.guild.id if interaction.guild else 0
            profile = await self.xp_db.get_user_profile(target.id, guild_id=gid)
            if interaction.guild and isinstance(target, discord.Member) and profile.total_xp > 0:
                await sync_member_rank_role(
                    interaction.guild,
                    target,
                    profile.level,
                    self.xp_db,
                    total_xp=profile.total_xp,
                )
            embed = build_rank_embed(profile, target)
            await interaction.response.send_message(embed=embed)

        @self.tree.command(name="profile", description="Show user XP and daily claim statistics.")
        @app_commands.describe(user="Optional member to inspect (defaults to you).")
        @app_commands.guild_only()
        async def profile_cmd(
            interaction: discord.Interaction,
            user: discord.Member | None = None,
        ) -> None:
            target = user or interaction.user
            gid = interaction.guild.id if interaction.guild else 0
            profile = await self.xp_db.get_user_profile(target.id, guild_id=gid)
            if interaction.guild and isinstance(target, discord.Member) and profile.total_xp > 0:
                await sync_member_rank_role(
                    interaction.guild,
                    target,
                    profile.level,
                    self.xp_db,
                    total_xp=profile.total_xp,
                )
            embed = build_profile_embed(profile, target)
            await interaction.response.send_message(embed=embed)

        @self.tree.command(
            name="setup",
            description="Automatically create rank roles, leaderboard & level-up channels (Admin only).",
        )
        @app_commands.guild_only()
        @app_commands.checks.has_permissions(administrator=True)
        async def setup_cmd(interaction: discord.Interaction) -> None:
            assert interaction.guild is not None
            assert isinstance(interaction.user, discord.Member)
            await interaction.response.defer(ephemeral=False)

            async def _progress(embed: discord.Embed) -> None:
                await interaction.edit_original_response(embed=embed)

            final_embed, success, _ = await run_guild_setup(
                interaction.guild,
                interaction.user,
                self.xp_db,
                progress_callback=_progress,
            )
            if success:
                await update_guild_leaderboard_message(
                    self.xp_db, self, interaction.guild, self.leaderboard_view
                )
            await interaction.edit_original_response(embed=final_embed)

        @self.tree.command(
            name="desetup",
            description="Remove rank roles and setup channels created by /setup (Admin only).",
        )
        @app_commands.guild_only()
        @app_commands.checks.has_permissions(administrator=True)
        async def desetup_cmd(interaction: discord.Interaction) -> None:
            assert interaction.guild is not None
            assert isinstance(interaction.user, discord.Member)
            await interaction.response.defer(ephemeral=False)
            final_embed, _ = await run_guild_desetup(
                interaction.guild,
                interaction.user,
                self.xp_db,
            )
            await interaction.edit_original_response(embed=final_embed)

        leaderboard_group = app_commands.Group(
            name="leaderboard",
            description="Display the Weekly, Monthly, or All-Time XP Leaderboard.",
            guild_only=True,
        )

        @leaderboard_group.command(name="weekly", description="Show the Weekly XP Leaderboard.")
        async def lb_weekly_cmd(interaction: discord.Interaction) -> None:
            embed = await build_period_embed(self.xp_db, "weekly", interaction.guild, self)
            await interaction.response.send_message(embed=embed, view=self.leaderboard_view)

        @leaderboard_group.command(name="monthly", description="Show the Monthly XP Leaderboard.")
        async def lb_monthly_cmd(interaction: discord.Interaction) -> None:
            embed = await build_period_embed(self.xp_db, "monthly", interaction.guild, self)
            await interaction.response.send_message(embed=embed, view=self.leaderboard_view)

        @leaderboard_group.command(name="alltime", description="Show the All-Time XP Leaderboard.")
        async def lb_alltime_cmd(interaction: discord.Interaction) -> None:
            embed = await build_period_embed(self.xp_db, "alltime", interaction.guild, self)
            await interaction.response.send_message(embed=embed, view=self.leaderboard_view)

        self.tree.add_command(leaderboard_group)

        welcome_group = app_commands.Group(
            name="welcome",
            description="Set or manage custom voice-channel join welcome messages.",
            guild_only=True,
        )

        @welcome_group.command(name="set", description="Set a custom VC join welcome message.")
        @app_commands.describe(
            message="Custom text spoken when joining VC (max 200 chars).",
            user="Optional user (defaults to you; whitelisted users can set for anyone).",
        )
        async def welcome_set_cmd(
            interaction: discord.Interaction,
            message: str,
            user: discord.Member | None = None,
        ) -> None:
            assert interaction.guild is not None
            assert isinstance(interaction.user, discord.Member)
            target = user or interaction.user
            is_whitelisted = await self.xp_db.is_welcome_whitelisted(
                interaction.guild.id, interaction.user.id, OWNER_USER_IDS
            )
            if target.id != interaction.user.id and not is_whitelisted:
                await interaction.response.send_message(
                    "❌ Doosre user ka custom welcome message sirf whitelisted user set kar sakta hai.",
                    ephemeral=True,
                )
                return

            existing = await self.xp_db.get_custom_welcome(interaction.guild.id, target.id)
            if existing is not None and not is_whitelisted:
                await interaction.response.send_message(
                    "❌ Custom welcome message pehle se set hai. Ek baar set hone ke baad sirf whitelisted user hi ise hata ya badal sakta hai.",
                    ephemeral=True,
                )
                return

            cleaned = normalize_shortcuts(_WHITESPACE_RE.sub(" ", message).strip())
            if not cleaned or len(cleaned) > 200 or not any(ch.isalnum() for ch in cleaned):
                await interaction.response.send_message(
                    "❌ Valid welcome message likho (1–200 characters).",
                    ephemeral=True,
                )
                return

            await self.xp_db.set_custom_welcome(
                interaction.guild.id, target.id, cleaned, interaction.user.id
            )
            await interaction.response.send_message(
                f"✅ {target.mention} ke liye custom VC welcome message set ho gaya:\n> {cleaned}"
            )

        @welcome_group.command(
            name="remove",
            description="Remove a custom VC join welcome message (Whitelisted users only).",
        )
        @app_commands.describe(user="User whose custom welcome message to remove (defaults to you).")
        async def welcome_remove_cmd(
            interaction: discord.Interaction,
            user: discord.Member | None = None,
        ) -> None:
            assert interaction.guild is not None
            assert isinstance(interaction.user, discord.Member)
            is_whitelisted = await self.xp_db.is_welcome_whitelisted(
                interaction.guild.id, interaction.user.id, OWNER_USER_IDS
            )
            if not is_whitelisted:
                await interaction.response.send_message(
                    "❌ Sirf whitelisted user hi custom welcome message hata sakta hai.",
                    ephemeral=True,
                )
                return

            target = user or interaction.user
            removed = await self.xp_db.remove_custom_welcome(interaction.guild.id, target.id)
            if removed:
                await interaction.response.send_message(
                    f"🗑️ {target.mention} ka custom VC welcome message hata diya gaya."
                )
            else:
                await interaction.response.send_message(
                    f"ℹ️ {target.mention} ka koi custom welcome message set nahi hai.",
                    ephemeral=True,
                )

        @welcome_group.command(
            name="whitelist",
            description="Manage whitelisted users who can remove custom welcome messages.",
        )
        @app_commands.describe(
            action="Add, remove, or list whitelisted users.",
            user="Member to add or remove from the whitelist.",
        )
        async def welcome_whitelist_cmd(
            interaction: discord.Interaction,
            action: Literal["add", "remove", "list"],
            user: discord.Member | None = None,
        ) -> None:
            assert interaction.guild is not None
            assert isinstance(interaction.user, discord.Member)
            can_manage = (
                interaction.user.id in OWNER_USER_IDS
                or interaction.user.guild_permissions.administrator
            )
            if not can_manage:
                await interaction.response.send_message(
                    "❌ Sirf bot owner ya server Administrator whitelist manage kar sakta hai.",
                    ephemeral=True,
                )
                return

            if action == "list":
                ids = await self.xp_db.list_welcome_whitelist(interaction.guild.id)
                owners_str = ", ".join(f"<@{uid}>" for uid in sorted(OWNER_USER_IDS))
                extra_str = ", ".join(f"<@{uid}>" for uid in ids) if ids else "None"
                await interaction.response.send_message(
                    f"**Welcome Whitelist**\n• Built-in Owners: {owners_str}\n• Server Whitelist: {extra_str}",
                    ephemeral=True,
                )
                return

            if user is None:
                await interaction.response.send_message(
                    f"`/welcome whitelist {action}` ke liye `user` select karo.",
                    ephemeral=True,
                )
                return

            if action == "add":
                await self.xp_db.add_welcome_whitelist(
                    interaction.guild.id, user.id, interaction.user.id
                )
                await interaction.response.send_message(
                    f"✅ {user.mention} ko welcome whitelist me add kar diya."
                )
            else:
                removed = await self.xp_db.remove_welcome_whitelist(interaction.guild.id, user.id)
                if removed:
                    await interaction.response.send_message(
                        f"🗑️ {user.mention} ko welcome whitelist se hata diya."
                    )
                else:
                    await interaction.response.send_message(
                        f"ℹ️ {user.mention} server whitelist me nahi tha.",
                        ephemeral=True,
                    )

        self.tree.add_command(welcome_group)

        automassage_group = app_commands.Group(
            name="automassage",
            description="Configure automatic DM & chat replies for trigger words like 'ip'.",
            guild_only=True,
            default_permissions=discord.Permissions(administrator=True),
        )

        @automassage_group.command(name="add", description="Add or update an auto-message trigger.")
        @app_commands.describe(
            trigger="Word or phrase to detect (e.g. ip).",
            response="Message to send automatically (e.g. Server IP: play.nexasmp.fun).",
            send_dm="Send the response in the user's DM (default: True).",
            send_chat="Send the response in the chat channel (default: True).",
        )
        @app_commands.checks.has_permissions(administrator=True)
        async def automassage_add_cmd(
            interaction: discord.Interaction,
            trigger: str,
            response: str,
            send_dm: bool = True,
            send_chat: bool = True,
        ) -> None:
            assert interaction.guild is not None
            norm_trigger = " ".join(trigger.strip().lower().split())
            resp_text = response.strip()
            if not norm_trigger or len(norm_trigger) > 50:
                await interaction.response.send_message(
                    "❌ Trigger 1–50 characters ka hona chahiye.", ephemeral=True
                )
                return
            if not resp_text or len(resp_text) > 1500:
                await interaction.response.send_message(
                    "❌ Response 1–1500 characters ka hona chahiye.", ephemeral=True
                )
                return
            if not send_dm and not send_chat:
                await interaction.response.send_message(
                    "❌ Kam se kam ek option (`send_dm` ya `send_chat`) True rakho.",
                    ephemeral=True,
                )
                return

            rule = await self.xp_db.set_auto_message(
                interaction.guild.id,
                norm_trigger,
                resp_text,
                send_dm=send_dm,
                send_chat=send_chat,
                created_by=interaction.user.id,
            )
            where = " + ".join(
                label for flag, label in ((rule.send_dm, "DM"), (rule.send_chat, "Chat")) if flag
            )
            await interaction.response.send_message(
                f"✅ Auto-message saved for **`{rule.trigger_text}`** ({where}):\n> {rule.response_text}"
            )

        @automassage_group.command(name="remove", description="Remove an auto-message trigger.")
        @app_commands.describe(trigger="Trigger word/phrase to remove.")
        @app_commands.checks.has_permissions(administrator=True)
        async def automassage_remove_cmd(
            interaction: discord.Interaction,
            trigger: str,
        ) -> None:
            assert interaction.guild is not None
            removed = await self.xp_db.remove_auto_message(interaction.guild.id, trigger)
            if removed:
                await interaction.response.send_message(
                    f"🗑️ Auto-message **`{' '.join(trigger.strip().lower().split())}`** remove kar diya."
                )
            else:
                await interaction.response.send_message(
                    f"ℹ️ Trigger **`{trigger.strip()}`** is server me set nahi hai.",
                    ephemeral=True,
                )

        @automassage_group.command(name="list", description="List all auto-message triggers in this server.")
        @app_commands.checks.has_permissions(administrator=True)
        async def automassage_list_cmd(interaction: discord.Interaction) -> None:
            assert interaction.guild is not None
            rules = self.xp_db.get_cached_auto_messages(interaction.guild.id)
            if not rules:
                await interaction.response.send_message(
                    "ℹ️ Abhi koi auto-message set nahi hai. `/automassage add` se add karo.",
                    ephemeral=True,
                )
                return
            lines = []
            for r in rules[:20]:
                where = "+".join(
                    label for flag, label in ((r.send_dm, "DM"), (r.send_chat, "Chat")) if flag
                )
                preview = r.response_text if len(r.response_text) <= 80 else f"{r.response_text[:77]}..."
                lines.append(f"• **`{r.trigger_text}`** ({where}) → {preview}")
            await interaction.response.send_message(
                "**Auto-Messages List**\n" + "\n".join(lines),
                ephemeral=True,
            )

        self.tree.add_command(automassage_group)

    async def setup_hook(self) -> None:
        await self.xp_db.initialize()
        await ensure_rank_config_schema(self.xp_db)
        self.leaderboard_view = LeaderboardView(self.xp_db, self)
        self.add_view(self.leaderboard_view)
        self.tree.on_error = self._on_app_command_error
        synced = await self.tree.sync()
        logger.info("Synced %d slash command(s).", len(synced))

    async def on_interaction(self, interaction: discord.Interaction) -> None:
        data = interaction.data or {}
        target = data.get("custom_id") or data.get("name") or "?"
        logger.info(
            "Interaction received: type=%s target=%s guild=%s user=%s",
            interaction.type.name,
            target,
            interaction.guild_id,
            interaction.user.id if interaction.user else None,
        )

    async def _on_app_command_error(
        self,
        interaction: discord.Interaction,
        error: app_commands.AppCommandError,
    ) -> None:
        if isinstance(error, app_commands.MissingPermissions):
            missing = ", ".join(error.missing_permissions)
            msg = f"❌ Missing required permission(s): **{missing}**."
        elif isinstance(error, app_commands.NoPrivateMessage):
            msg = "This command can only be used inside a Discord server."
        elif isinstance(error, app_commands.TransformerError):
            msg = "❌ Could not resolve that channel/option. Make sure the bot has **View Channel** permission."
        else:
            logger.exception("Slash command error: %s", error)
            msg = "An unexpected error occurred while executing that command."
        if interaction.response.is_done():
            await interaction.followup.send(msg, ephemeral=True)
        else:
            await interaction.response.send_message(msg, ephemeral=True)

    async def on_member_join(self, member: discord.Member) -> None:
        if member.bot:
            return
        profile = await self.xp_db.get_user_profile(member.id, guild_id=member.guild.id)
        if profile.total_xp <= 0:
            return
        await sync_member_rank_role(
            member.guild,
            member,
            profile.level,
            self.xp_db,
            total_xp=profile.total_xp,
            announce_if_changed=False,
        )

    async def _period_rollover_loop(self) -> None:
        """Periodically archive ended weekly/monthly periods and refresh live leaderboards."""
        while not self.is_closed():
            await asyncio.sleep(300)
            try:
                archived = await self.xp_db.rollover_periods_if_needed()
                if archived:
                    for guild in list(self.guilds):
                        await update_guild_leaderboard_message(
                            self.xp_db, self, guild, self.leaderboard_view
                        )
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                logger.exception("Leaderboard rollover loop error: %s", exc)

    async def on_ready(self) -> None:
        user_label = f"{self.user} (ID: {self.user.id})" if self.user else "Unknown"
        logger.info("Google TTS Bot online as %s | Guilds: %d | FFmpeg: %s", user_label, len(self.guilds), self.ffmpeg_path)
        for guild in list(self.guilds):
            await update_guild_leaderboard_message(
                self.xp_db, self, guild, self.leaderboard_view
            )
        if self._rollover_task is None or self._rollover_task.done():
            self._rollover_task = asyncio.create_task(
                self._period_rollover_loop(),
                name="xp-rollover-loop",
            )

    async def on_guild_join(self, guild: discord.Guild) -> None:
        await update_guild_leaderboard_message(
            self.xp_db, self, guild, self.leaderboard_view
        )

    async def on_voice_state_update(
        self,
        member: discord.Member,
        before: discord.VoiceState,
        after: discord.VoiceState,
    ) -> None:
        if member.bot or member.guild is None:
            return

        guild = member.guild
        state = self.get_state(guild.id)
        if not state.enabled:
            return

        vc = guild.voice_client
        connected_vc_id = (
            vc.channel.id
            if isinstance(vc, discord.VoiceClient) and vc.is_connected() and vc.channel
            else None
        )
        if connected_vc_id is None:
            return

        joined_our_vc = (
            after.channel is not None
            and after.channel.id == connected_vc_id
            and (before.channel is None or before.channel.id != connected_vc_id)
        )
        left_our_vc = (
            before.channel is not None
            and before.channel.id == connected_vc_id
            and (after.channel is None or after.channel.id != connected_vc_id)
        )
        if joined_our_vc:
            custom_msg = (
                await self.xp_db.get_custom_welcome(guild.id, member.id)
                if self.xp_db._conn is not None
                else None
            )
            announcement = (
                custom_msg
                or CUSTOM_USER_JOIN_ANNOUNCEMENTS.get(member.id)
                or format_join_announcement(member.display_name or member.name)
            )
            logger.info("Announcing join in guild %s: %s", guild.id, announcement)
            self._ensure_worker(guild.id)
            await state.queue.put((guild, announcement, "en"))
        elif left_our_vc:
            announcement = format_leave_announcement(member.display_name or member.name)
            logger.info("Announcing leave in guild %s: %s", guild.id, announcement)
            self._ensure_worker(guild.id)
            await state.queue.put((guild, announcement, "en"))

    async def _award_chat_xp(self, message: discord.Message) -> None:
        assert message.guild is not None
        if self.xp_db._conn is None:
            return
        content = (message.content or "").strip()
        if not content:
            return
        if not content.startswith("..") and _COMMAND_PREFIX_RE.match(content):
            return

        result = await self.xp_db.award_message_xp(
            message.author.id,
            message.guild.id,
            xp_amount=self.xp_per_message,
            cooldown_seconds=self.xp_cooldown_seconds,
        )
        if not result.awarded:
            return

        if isinstance(message.author, discord.Member):
            await sync_member_rank_role(
                message.guild,
                message.author,
                result.new_level,
                self.xp_db,
                total_xp=result.total_xp,
                old_level=result.old_level,
                announce_if_changed=True,
            )

        if self.xp_db.should_refresh_leaderboard(message.guild.id):
            await update_guild_leaderboard_message(
                self.xp_db, self, message.guild, self.leaderboard_view
            )

    async def _handle_first_message_welcome(self, message: discord.Message) -> None:
        """On a user's very first message in a guild, assign Bronze (Lvl 1) & send a short guide."""
        assert message.guild is not None
        if self.xp_db._conn is None:
            return
        if self.xp_db.is_user_welcomed(message.guild.id, message.author.id):
            return

        is_first, user_level = await self.xp_db.register_first_message_user(
            message.guild.id, message.author.id
        )
        if not is_first:
            return

        if isinstance(message.author, discord.Member):
            await sync_member_rank_role(
                message.guild,
                message.author,
                user_level,
                self.xp_db,
                announce_if_changed=False,
            )

        embed = discord.Embed(
            title="👋 Welcome to NEXA TTS Ranking!",
            description=(
                f"You've been added to **🥉 Bronze (Level {user_level})**.\n\n"
                "**How this system works:**\n"
                f"• Simply chat in any channel to earn **{self.xp_per_message} XP** per message ({int(self.xp_cooldown_seconds)}s cooldown).\n"
                "• Level up (`100 × Level²` XP) to unlock **Silver → Gold → Platinum → Diamond → Master → Legend** roles automatically.\n"
                "• Use `/rank`, `/profile`, `/leaderboard`, or `/help` anytime!"
            ),
            color=0xCD7F32,
        )
        embed.set_footer(text=f"{message.guild.name} • NEXA TTS by bluenugget")

        try:
            await message.author.send(embed=embed)
        except (discord.Forbidden, discord.HTTPException):
            try:
                await message.reply(embed=embed, mention_author=False, delete_after=30.0)
            except (discord.Forbidden, discord.HTTPException):
                pass

    async def _handle_auto_messages(self, message: discord.Message) -> None:
        assert message.guild is not None
        if self.xp_db._conn is None:
            return
        content = (message.content or "").strip()
        if not content or (not content.startswith("..") and _COMMAND_PREFIX_RE.match(content)):
            return
        rules = self.xp_db.get_cached_auto_messages(message.guild.id)
        if not rules:
            return
        normalized = " ".join(content.lower().split())
        for rule in rules:
            if normalized != rule.trigger_text:
                continue
            if not self.xp_db.can_trigger_auto_message(message.guild.id, message.author.id, rule.trigger_text):
                return
            if rule.send_chat:
                try:
                    await message.reply(rule.response_text, mention_author=False)
                except (discord.Forbidden, discord.HTTPException):
                    pass
            if rule.send_dm:
                try:
                    await message.author.send(rule.response_text)
                except (discord.Forbidden, discord.HTTPException):
                    pass
            return

    async def on_message(self, message: discord.Message) -> None:
        if message.guild is None or message.author.bot or message.webhook_id is not None:
            return

        # First-time user auto-Bronze + short "how it works" guide (no bonus XP).
        await self._handle_first_message_welcome(message)

        # Automatic chat XP (any normal message in any channel, anti-spam cooldown).
        await self._award_chat_xp(message)

        # Auto-message triggers (e.g. "ip" -> send configured DM & chat reply).
        await self._handle_auto_messages(message)

        guild = message.guild
        state = self.get_state(guild.id)
        if not state.enabled:
            return

        vc = guild.voice_client
        connected_vc_id = vc.channel.id if isinstance(vc, discord.VoiceClient) and vc.is_connected() and vc.channel else state.target_vc_id
        if connected_vc_id is None:
            return

        if message.channel.id != connected_vc_id and message.channel.id != state.extra_channel_id:
            return

        if len(message.content) > self.max_length:
            return

        cleaned = clean_message_text(message)
        if not cleaned:
            return

        author_name = getattr(message.author, "display_name", "") or getattr(message.author, "name", "")
        spoken_text = format_chat_message(author_name, cleaned)
        lang = resolve_tts_lang(cleaned, state.lang)
        self._ensure_worker(guild.id)
        await state.queue.put((guild, spoken_text, lang))

    async def close(self) -> None:
        if self._rollover_task and not self._rollover_task.done():
            self._rollover_task.cancel()
        for state in self.states.values():
            if state.worker_task and not state.worker_task.done():
                state.worker_task.cancel()
        await self.xp_db.close()
        await super().close()


def main() -> int:
    parser = argparse.ArgumentParser(description="Simple Google TTS Discord Bot")
    parser.add_argument("--check", action="store_true", help="Verify token and FFmpeg without connecting.")
    args = parser.parse_args()

    load_dotenv(Path(__file__).resolve().parent / ".env", override=False)
    token = os.getenv("DISCORD_BOT_TOKEN", "").strip()
    default_lang = (os.getenv("DEFAULT_LANG", "hi").strip() or "hi").lower()
    default_tld = os.getenv("DEFAULT_TLD", "co.in").strip() or "co.in"
    max_length = int(os.getenv("MAX_MESSAGE_LENGTH", "300").strip() or "300")
    ffmpeg_path = detect_ffmpeg_path(os.getenv("FFMPEG_PATH"))
    xp_per_message = int(os.getenv("XP_PER_MESSAGE", str(CHAT_XP_REWARD)).strip() or CHAT_XP_REWARD)
    xp_cooldown = float(
        os.getenv("XP_COOLDOWN_SECONDS", str(CHAT_XP_COOLDOWN_SECONDS)).strip()
        or CHAT_XP_COOLDOWN_SECONDS
    )
    enable_members_intent = os.getenv("ENABLE_MEMBERS_INTENT", "false").strip().lower() in {
        "1", "true", "yes", "on",
    }

    if args.check:
        ffmpeg_ok = bool(shutil.which(ffmpeg_path) or Path(ffmpeg_path).exists())
        print(f"FFmpeg: {ffmpeg_path} (found={ffmpeg_ok})")
        print(f"Default lang: {default_lang} (tld={default_tld})")
        print(f"Token configured: {bool(token and not token.startswith('your_'))}")
        return 0 if (ffmpeg_ok and token and not token.startswith("your_")) else 1

    if not token or token.startswith("your_"):
        print("Error: DISCORD_BOT_TOKEN missing in .env", file=sys.stderr)
        return 1

    bot = GoogleTTSBot(
        default_lang=default_lang,
        default_tld=default_tld,
        max_length=max_length,
        ffmpeg_path=ffmpeg_path,
        enable_members_intent=enable_members_intent,
        xp_per_message=xp_per_message,
        xp_cooldown_seconds=xp_cooldown,
    )
    try:
        bot.run(token, log_handler=None)
    except discord.PrivilegedIntentsRequired:
        logger.error("Enable 'Message Content Intent' in Discord Developer Portal -> Bot.")
        return 1
    except discord.LoginFailure:
        logger.error("Invalid DISCORD_BOT_TOKEN in .env.")
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
