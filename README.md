# Simple Google TTS Discord Bot + Daily XP Leaderboard

A lightweight Discord bot using **Google TTS (`gTTS`)** and **FFmpeg** for Hindi/English voice chat playback, plus a persistent **Daily XP, Leveling & Automatic Leaderboard** system (`Asia/Kolkata`).

## Setup

1. Install FFmpeg and Python 3.12+.
2. Install dependencies:
   ```bash
   python -m venv .venv
   .venv/Scripts/pip install -r requirements.txt   # Windows
   # or: .venv/bin/pip install -r requirements.txt  # Linux
   ```
3. Copy `.env.example` to `.env` and set `DISCORD_BOT_TOKEN`.
4. Enable **Message Content Intent** in the Discord Developer Portal under **Bot**.
5. Required Bot Permissions:
   - **Voice & TTS**: `View Channels`, `Send Messages`, `Read Message History`, `Connect`, `Speak`, `Use Voice Activity`
   - **XP & Leaderboard**: `Manage Channels`, `Embed Links`, `Manage Messages` (for auto-creating & maintaining the read-only `🏆・leaderboard` channel)
6. Run the bot:
   ```bash
   .venv/Scripts/python bot.py
   ```

## Commands

### Google TTS
- `/join [channel]` — Join your current voice channel (auto-reads VC chat; announces `"This bot is created by bluenugget"`)
- `/leave` — Leave the voice channel
- `/setchannel [channel]` — Optional extra text/voice channel to read
- `/tts on|off` — Toggle automatic TTS
- `/lang hi|en|auto` — Switch between Hindi (`hi`), Indian English (`en`), or Auto
- `/pause`, `/resume`, `/skip`, `/clear`, `/status`

### XP, Levels & Leaderboard
- Send **`tts daily`** (case-insensitive) once per day (`00:00 Asia/Kolkata` reset) to earn **20 XP**.
- `/rank [user]` — View XP, level (`100 × Level²`), rank tier (`Bronze` → `Legend`), and progress bar
- `/profile [user]` — View full activity & daily claim stats
- `/leaderboard weekly` — Weekly Top 10 (resets Monday `00:00 IST`, archives previous week)
- `/leaderboard monthly` — Monthly Top 10 (resets 1st of month `00:00 IST`, archives previous month)
- `/leaderboard alltime` — Lifetime XP Top 10 (never resets)

## Database

Stored in `data/tts_xp.db` (SQLite WAL mode):
- `users`, `daily_claims` (`UNIQUE(discord_id, claim_date)`), `xp_transactions`, `leaderboard_periods`, `leaderboard_messages`.
