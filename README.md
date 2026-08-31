# Discord Soundboard Bot (Overlapping Audio + Persistent Soundboard)

This bot provides a button-based soundboard with support for **.mp3**, **.wav**, and **.ogg**.
It supports:
- **Overlapping playback** (multiple sounds can play at once)
- **User entry sounds** and **admin-set entry sounds**
- A **persistent soundboard channel** that displays **all pages**
- Silent button interactions (no chat spam)
- Sounds stored locally in `./sounds`
- Config stored in JSON files

> **Security note:** The bot reads its token from `.env`.  
> Never upload or commit your real `.env` to public places.

---

## Files & Folders

- `Bot.py` — main bot file
- `sounds/` — uploaded sound files
- `sounds.json` — sound name -> filename mapping
- `entry_sounds.json` — user_id -> sound name
- `soundboard_channels.json` — guild_id -> channel_id for the persistent board
- `soundboard_messages.json` — guild_id -> list of message IDs for persistent pages
- `.env` — your real token (not included here)
- `.env.example` — template for safe sharing

All other JSON/JSONL files (`sounds.json`, `sound_stats.json`, `play_history.jsonl`,
etc.) are created automatically on first run to hold per-deployment state — they're
gitignored on purpose since they're runtime data, not source.

---

## Requirements

- Python **3.10+** (3.11+ recommended)
- `ffmpeg` installed and available on PATH
- Python packages listed in `requirements.txt`

---

## Install (Windows)

1. Install Python from python.org.
2. Install FFmpeg:
   - Download a Windows build of FFmpeg
   - Extract it
   - Add the `bin` folder to your **PATH**
3. In your bot folder:

```bash
python -m venv .venv
.venv\Scripts\activate
pip install -r requirements.txt
```

4. Create your `.env`:

```bash
copy .env.example .env
```

5. Edit `.env` and add your token:

```env
DISCORD_BOT_TOKEN=YOUR_TOKEN_HERE
```

6. Run:

```bash
python Bot.py
```

---

## Install (Linux / macOS)

1. Install FFmpeg:

```bash
# Debian/Ubuntu
sudo apt-get update
sudo apt-get install -y ffmpeg

# macOS (Homebrew)
brew install ffmpeg
```

2. In your bot folder:

```bash
python3 -m venv .venv
source .venv/bin/activate
pip install -r requirements.txt
```

3. Create and edit your `.env`:

```bash
cp .env.example .env
nano .env
```

4. Run:

```bash
python3 Bot.py
```

---

## Discord Developer Portal Setup

1. Create an application and bot.
2. Enable permissions:
   - **View Channels**
   - **Send Messages**
   - **Embed Links**
   - **Attach Files**
   - **Connect**
   - **Speak**
3. Invite the bot to your server with appropriate permissions.

> This bot uses **slash commands**, so **Message Content Intent is not required**.

---

## Commands

### General
- `/help` — list every command, grouped by category (the full, current list — this
  README only calls out the highlights)
- `/botinfo` — sound/category/play counts and uptime
- `/join` — bot joins your voice channel
- `/leave` — bot leaves voice
- `/nowplaying` — see what's currently mixing in voice
- `/addsound name:<name> file:<attachment>` — add a new sound (rejects files longer
  than the server's `/maxduration` limit, and warns if the audio matches an existing
  sound)
- `/maxduration seconds:<n>` — **admin**: cap how long new sounds may be (0 = no cap)
- `/listsounds` — list all sounds
- `/soundboard` — post a paginated soundboard anywhere

### Entry & leave sounds
- `/entrysound sound_name:<name|off>` — set/remove your **own** entry sound
- `/setentrysound member:<user> sound_name:<name|off>` — **admin** set/remove someone else's entry sound
- `/leavesound sound_name:<name|off>` — set/remove your **own** leave sound
- `/setleavesound member:<user> sound_name:<name|off>` — **admin** set/remove someone else's leave sound
- `/entryleavecooldown seconds:<n>` — **admin**: how often (in seconds) a user's entry/leave
  sound is allowed to replay, per server. Defaults to 1 hour; `0` disables the cooldown so it
  plays every single join/leave. Leave `seconds` empty to just view the current setting.

### Persistent board
- `/setsoundboardchannel channel:<text channel>`  
  Sets the persistent soundboard channel and posts **all pages** there.
  The bot will delete old persistent pages and repost updated ones when new sounds are added.

---

## Hosting Notes

- If you want the bot to survive restarts reliably:
  - Run it on a small VPS, home server, or always-on machine.
  - Consider using a process manager:
    - Linux: `systemd`, `pm2`, or `supervisor`
    - Windows: Task Scheduler

---

## Troubleshooting

### “PyNaCl library needed in order to use voice”
Install PyNaCl:

```bash
pip install PyNaCl
```

### No sound / FFmpeg errors
Make sure FFmpeg is installed and on PATH:

```bash
ffmpeg -version
```

### Buttons don’t work after restart
Re-run `/soundboard` or rely on `/setsoundboardchannel` which reposts fresh persistent pages on startup.
