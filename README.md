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
- `music.py` — the `/music` commands (see Music)
- `sounds/` — uploaded sound files
- `sounds.json` — sound name -> filename mapping
- `entry_sounds.json` — user_id -> sound name
- `soundboard_channels.json` — guild_id -> channel_id for the persistent board
- `soundboard_messages.json` — guild_id -> list of message IDs for persistent pages
- `.env` — your real token (not included here)
- `.env.example` — template for safe sharing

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
- `/join` — bot joins your voice channel
- `/leave` — bot leaves voice
- `/addsound name:<name> file:<attachment>` — add a new sound
- `/listsounds` — list all sounds
- `/soundboard` — post a paginated soundboard anywhere

### Entry sounds
- `/entrysound sound_name:<name|off>` — set/remove your **own** entry sound
- `/setentrysound member:<user> sound_name:<name|off>` — **admin** set/remove someone else's entry sound

### Persistent board
- `/setsoundboardchannel channel:<text channel>`  
  Sets the persistent soundboard channel and posts **all pages** there.
  The bot will delete old persistent pages and repost updated ones when new sounds are added.

---

## Music

`/music` plays songs in your voice channel, with a queue — from **YouTube** (links, search, playlists), **Spotify** links (each song is found and played from YouTube), and **SoundCloud**, Bandcamp and the other sites [yt-dlp](https://github.com/yt-dlp/yt-dlp) knows. Music plays through the same mix as the soundboard, so sounds still play on top (both at the same level while they overlap). The code is in `music.py`.

| Command | |
|---|---|
| `/music play query:<link or words> [next:true]` | Add a song or playlist (words search YouTube). `next` puts it at the front. |
| `/music search query:<words>` | Pick from YouTube's top 5. |
| `/music skip` | Skip — whoever asked for the song, or anyone with **Manage Server**, at once; anyone else votes (half the channel). |
| `/music skipto position:<n>` | Jump ahead in the queue (Manage Server, or if you're the only one listening). |
| `/music pause` · `/music resume` | |
| `/music stop` | Stop and clear the queue (Manage Server, or if you're the only one listening). |
| `/music queue` · `/music nowplaying` | What's next; what's on, and how far along. |
| `/music shuffle` · `/music loop mode:<off/song/queue>` | |
| `/music remove position:<n>` · `/music move position:<n> to:<n>` · `/music clear` | Remove your own songs (anyone's with Manage Server). |
| `/music seek at:<1:30>` · `/music volume percent:<0–200>` | Music's own volume; `/volume` is still the bot's overall. |

Each song gets a **Now playing** message, with Pause, Skip, Stop, Loop and Queue buttons that follow the same rules. Commands only work from the voice channel the bot's playing in (unless nobody's listening there). When everyone leaves, the music pauses; `/music resume` brings the bot to your channel and carries on. `/stop` stops sounds only; `/leave` stops everything. Music keeps the idle timeout from disconnecting the bot.

**Needs:** `yt-dlp[default,deno]` (in `requirements.txt` — Deno is the JavaScript runtime YouTube now requires) and ffmpeg (already in the image). After updating, rebuild the bot's image so they're installed.

**Spotify** single songs work as they are. Albums and playlists need a free Spotify app: [developer.spotify.com/dashboard](https://developer.spotify.com/dashboard) → **Create app** (any name; redirect URI `http://127.0.0.1:8888/callback` — unused; tick **Web API**) → **Settings** → copy the **Client ID** and **Client secret** into `.env` as `SPOTIFY_CLIENT_ID` / `SPOTIFY_CLIENT_SECRET`, and restart. (Spotify no longer lets apps read playlists Spotify made itself — copy those songs into a playlist of your own.)

**Age-restricted YouTube videos** need a sign-in: put a `cookies.txt` from a signed-in, age-verified YouTube account (exported in a private window, then closed without signing out — see the watch party's README) in the bot's folder and add `YT_COOKIES_FILE=/app/yt-cookies.txt` to `.env`.

---

## LAN party site (optional)

Every sound button can also play on the LAN party site's TV. Add these to `.env` (the site's admin page shows both: Event settings → At the party → Discord soundboard), then restart the bot:

```env
LANPARTY_URL=http://10.0.0.107:8088
LANPARTY_SOUNDBOARD_KEY=the key from the admin page
```

- Someone in a voice channel: the sound plays there as usual, and on the TV too.
- Someone **not** in a voice channel: it plays on the TV only, with the same cooldowns. If the site can't play it (off, quiet hours, can't reach it), they get the usual "Join a voice channel first."
- The site asks for each sound file the first time it's wanted, and the bot sends it.
- Without those two settings, nothing changes.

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
