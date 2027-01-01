"""Tests for Simple Google TTS Discord Bot."""

from pathlib import Path
from types import SimpleNamespace

from bot import (
    GoogleTTSBot,
    clean_display_name,
    clean_message_text,
    detect_ffmpeg_path,
    format_chat_message,
    format_join_announcement,
    format_leave_announcement,
    resolve_tts_lang,
    synthesize_gtts_to_file,
)


def _msg(content: str):
    return SimpleNamespace(content=content, mentions=[], channel_mentions=[], role_mentions=[])


def test_clean_message_text() -> None:
    assert clean_message_text(_msg("/join")) == ""
    assert clean_message_text(_msg("😂😂")) == ""
    assert clean_message_text(_msg("???")) == ""
    assert clean_message_text(_msg("hello https://example.com **bhai**")) == "hello bhai"
    assert clean_message_text(_msg("ok")) == "okay"
    assert clean_message_text(_msg("KK bhai!")) == "okay bhai!"
    assert clean_message_text(_msg("ok, book this")) == "okay, book this"


def test_resolve_tts_lang() -> None:
    assert resolve_tts_lang("मेरा नाम रुद्र है", "auto") == "hi"
    assert resolve_tts_lang("kese ho bhai", "auto") == "hi"
    assert resolve_tts_lang("what are you doing", "auto") == "en"
    assert resolve_tts_lang("what are you doing", "hi") == "hi"


def test_bot_registers_slash_commands() -> None:
    bot = GoogleTTSBot(ffmpeg_path=detect_ffmpeg_path())
    names = {c.name for c in bot.tree.get_commands()}
    assert {"join", "leave", "setchannel", "tts", "lang", "pause", "resume", "skip", "clear", "status", "help", "serverinfo", "welcome", "automassage"}.issubset(names)


def test_format_helpers() -> None:
    assert clean_display_name("🔥 Rudra 😎") == "Rudra"
    assert clean_display_name("😂😂") == "Someone"
    assert format_join_announcement("🔥 Rudra") == "Rudra joined the channel"
    assert format_leave_announcement("🔥 Rudra") == "Rudra left the channel"
    assert format_chat_message("Rudra", "kaise ho bhai") == "Rudra said kaise ho bhai"


async def test_join_and_chat_events_enqueue_expected_text(monkeypatch, tmp_path: Path) -> None:
    import bot as bot_mod

    class _FakeVC:
        def __init__(self, channel_id: int) -> None:
            self.channel = SimpleNamespace(id=channel_id)

        def is_connected(self) -> bool:
            return True

    monkeypatch.setattr(bot_mod.discord, "VoiceClient", _FakeVC)

    tts_bot = GoogleTTSBot(ffmpeg_path=detect_ffmpeg_path(), xp_db_path=tmp_path / "bot.db")
    await tts_bot.xp_db.initialize()
    monkeypatch.setattr(tts_bot, "_ensure_worker", lambda guild_id: None)

    from unittest.mock import AsyncMock

    guild = SimpleNamespace(id=1, name="Test", voice_client=_FakeVC(555), text_channels=[], me=None)
    member = SimpleNamespace(
        id=42,
        bot=False,
        guild=guild,
        display_name="Rudra",
        name="rudra",
        send=AsyncMock(),
    )

    # Join our VC -> announces join in English
    await tts_bot.on_voice_state_update(
        member,
        SimpleNamespace(channel=None),
        SimpleNamespace(channel=SimpleNamespace(id=555)),
    )
    # Mute toggle in same VC -> ignored
    await tts_bot.on_voice_state_update(
        member,
        SimpleNamespace(channel=SimpleNamespace(id=555)),
        SimpleNamespace(channel=SimpleNamespace(id=555)),
    )
    # Chat message in our VC -> "<user> said <text>"
    msg = SimpleNamespace(
        guild=guild,
        channel=SimpleNamespace(id=555),
        author=member,
        webhook_id=None,
        content="kaise ho bhai",
        mentions=[],
        channel_mentions=[],
        role_mentions=[],
    )
    await tts_bot.on_message(msg)

    # Leave our VC -> announces leave in English
    await tts_bot.on_voice_state_update(
        member,
        SimpleNamespace(channel=SimpleNamespace(id=555)),
        SimpleNamespace(channel=None),
    )

    # Owners join our VC -> custom owner announcement for both IDs
    for owner_id in (1456024582451367987, 870265376448065536):
        owner = SimpleNamespace(id=owner_id, bot=False, guild=guild, display_name="Someone", name="someone")
        await tts_bot.on_voice_state_update(
            owner,
            SimpleNamespace(channel=None),
            SimpleNamespace(channel=SimpleNamespace(id=555)),
        )

    q = tts_bot.get_state(1).queue
    assert q.qsize() == 5
    _, first_text, first_lang = q.get_nowait()
    _, second_text, second_lang = q.get_nowait()
    _, third_text, third_lang = q.get_nowait()
    _, fourth_text, fourth_lang = q.get_nowait()
    _, fifth_text, fifth_lang = q.get_nowait()
    assert (first_text, first_lang) == ("Rudra joined the channel", "en")
    assert (second_text, second_lang) == ("Rudra said kaise ho bhai", "hi")
    assert (third_text, third_lang) == ("Rudra left the channel", "en")
    assert (fourth_text, fourth_lang) == ("BlueNugget Owner of this bot has joined the voice chat.", "en")
    assert (fifth_text, fifth_lang) == ("BlueNugget Owner of this bot has joined the voice chat.", "en")
    assert member.send.await_count == 1
    await tts_bot.close()


def test_real_gtts_synthesis(tmp_path: Path) -> None:
    out = tmp_path / "hello.mp3"
    synthesize_gtts_to_file("mera naam rudra hai, kaise ho bhai?", "hi", "co.in", out)
    assert out.exists() and out.stat().st_size > 1000


async def test_custom_welcome_whitelist_and_anu_bhai_join(tmp_path: Path, monkeypatch) -> None:
    import bot as bot_mod

    class _FakeVC:
        def __init__(self, cid: int) -> None:
            self.channel = SimpleNamespace(id=cid)

        def is_connected(self) -> bool:
            return True

    monkeypatch.setattr(bot_mod.discord, "VoiceClient", _FakeVC)
    tts_bot = GoogleTTSBot(ffmpeg_path=detect_ffmpeg_path(), xp_db_path=tmp_path / "welcome.db")
    await tts_bot.xp_db.initialize()
    monkeypatch.setattr(tts_bot, "_ensure_worker", lambda guild_id: None)

    guild = SimpleNamespace(id=1, name="Test", voice_client=_FakeVC(555), text_channels=[], me=None)

    # Built-in happy birthday anu bhai for 1111215585414623283
    anu = SimpleNamespace(id=1111215585414623283, bot=False, guild=guild, display_name="Anu", name="anu")
    await tts_bot.on_voice_state_update(anu, SimpleNamespace(channel=None), SimpleNamespace(channel=SimpleNamespace(id=555)))

    # Custom DB welcome + whitelist check
    assert await tts_bot.xp_db.is_welcome_whitelisted(1, 1456024582451367987, bot_mod.OWNER_USER_IDS) is True
    assert await tts_bot.xp_db.is_welcome_whitelisted(1, 999, bot_mod.OWNER_USER_IDS) is False
    await tts_bot.xp_db.add_welcome_whitelist(1, 999, added_by=1456024582451367987)
    assert await tts_bot.xp_db.is_welcome_whitelisted(1, 999, bot_mod.OWNER_USER_IDS) is True
    assert await tts_bot.xp_db.list_welcome_whitelist(1) == [999]

    await tts_bot.xp_db.set_custom_welcome(1, 42, "Swagat hai Rudra bhai", set_by=42)
    rudra = SimpleNamespace(id=42, bot=False, guild=guild, display_name="Rudra", name="rudra")
    await tts_bot.on_voice_state_update(rudra, SimpleNamespace(channel=None), SimpleNamespace(channel=SimpleNamespace(id=555)))

    assert await tts_bot.xp_db.remove_custom_welcome(1, 42) is True
    assert await tts_bot.xp_db.get_custom_welcome(1, 42) is None
    assert await tts_bot.xp_db.remove_welcome_whitelist(1, 999) is True

    q = tts_bot.get_state(1).queue
    assert q.qsize() == 2
    _, first_text, first_lang = q.get_nowait()
    _, second_text, second_lang = q.get_nowait()
    assert (first_text, first_lang) == ("happy birthday anu bhai", "en")
    assert (second_text, second_lang) == ("Swagat hai Rudra bhai", "en")
    await tts_bot.close()


async def test_auto_message_trigger_dm_and_chat(tmp_path: Path) -> None:
    from unittest.mock import AsyncMock

    tts_bot = GoogleTTSBot(ffmpeg_path=detect_ffmpeg_path(), xp_db_path=tmp_path / "automsg.db")
    await tts_bot.xp_db.initialize()
    await tts_bot.xp_db.set_auto_message(1, "ip", "IP: play.nexasmp.fun", send_dm=True, send_chat=True, created_by=1)

    guild = SimpleNamespace(id=1, name="Test", voice_client=None, text_channels=[], me=None)
    author = SimpleNamespace(id=42, bot=False, guild=guild, display_name="Rudra", name="rudra", send=AsyncMock())

    # Should not match "vip" or sentences containing "ip"
    for non_exact in ("i am vip", "server ip?"):
        msg_other = SimpleNamespace(guild=guild, channel=SimpleNamespace(id=99), author=author, webhook_id=None, content=non_exact, reply=AsyncMock())
        await tts_bot._handle_auto_messages(msg_other)
        assert msg_other.reply.await_count == 0
        assert author.send.await_count == 0

    # Should match exact "IP" (case-insensitive) and send both chat reply & DM
    msg_ip = SimpleNamespace(guild=guild, channel=SimpleNamespace(id=99), author=author, webhook_id=None, content="IP", reply=AsyncMock())
    await tts_bot._handle_auto_messages(msg_ip)
    msg_ip.reply.assert_awaited_once_with("IP: play.nexasmp.fun", mention_author=False)
    author.send.assert_awaited_once_with("IP: play.nexasmp.fun")

    # Cooldown prevents immediate duplicate spam
    msg_ip2 = SimpleNamespace(guild=guild, channel=SimpleNamespace(id=99), author=author, webhook_id=None, content="ip", reply=AsyncMock())
    await tts_bot._handle_auto_messages(msg_ip2)
    assert msg_ip2.reply.await_count == 0

    assert await tts_bot.xp_db.remove_auto_message(1, "ip") is True
    assert tts_bot.xp_db.get_cached_auto_messages(1) == []
    await tts_bot.close()
