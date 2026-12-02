"""Music for the soundboard bot: the /music commands, with a queue per server.

Songs come from YouTube (links, search, playlists), SoundCloud and the other sites yt-dlp knows, and Spotify links
(each matched to the same song on YouTube). Music plays through the soundboard's AudioMixer, alongside the sounds,
so sounds still play while music is on.

Bot.py calls setup() once; everything else lives here.
"""
from __future__ import annotations

import asyncio
import audioop  # see the note in Bot.py: Python 3.12 or earlier, or the audioop-lts package
import base64
import collections
import html
import json
import logging
import math
import os
import random
import re
import shlex
import time
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import parse_qs, urlparse

import aiohttp
import discord
from discord import app_commands
from discord.ext import tasks

try:
    import yt_dlp
except ImportError:  # the bot still runs; /music says what's missing
    yt_dlp = None

log = logging.getLogger("soundboard.music")

COOKIES_FILE = (os.getenv("YT_COOKIES_FILE") or "").strip()  # for age-restricted videos (README → Music)
SPOTIFY_ID = (os.getenv("SPOTIFY_CLIENT_ID") or "").strip()
SPOTIFY_SECRET = (os.getenv("SPOTIFY_CLIENT_SECRET") or "").strip()
SETTINGS_FILE = Path("music_settings.json")  # guild_id -> {"volume": 0.8}
MAX_QUEUE = 500
MAX_ADD = 200  # songs added from one playlist or album
QUEUE_PAGE = 10
EMBED_COLOR = 0x39FF9C
FRESH_FOR = 300   # seconds a looked-up audio address is used for
PREFETCH_AT = 20  # seconds before a song ends that the next one is looked up

_bot = None
_deps: dict = {}
_loop: asyncio.AbstractEventLoop | None = None
players: dict[int, "GuildMusic"] = {}


class MusicError(Exception):
    """Something to tell the person who asked, as is."""


# =========================
# Settings
# =========================

def _load_settings() -> dict:
    try:
        data = json.loads(SETTINGS_FILE.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except (OSError, ValueError):
        return {}


_settings = _load_settings()


def _save_settings() -> None:
    tmp = SETTINGS_FILE.with_suffix(".tmp")
    try:
        tmp.write_text(json.dumps(_settings, indent=2), encoding="utf-8")
        os.replace(tmp, SETTINGS_FILE)
    except OSError as e:
        log.warning("Couldn't save %s: %s", SETTINGS_FILE, e)


# =========================
# Finding songs (yt-dlp, Spotify)
# =========================

@dataclass
class Track:
    title: str
    url: str                    # what yt-dlp is given: the song's page, or "ytsearch1:…" for a Spotify song
    requester_id: int
    duration: float | None = None
    page_url: str | None = None  # a link people can open
    source: str = "YouTube"
    thumbnail: str | None = None
    stream_url: str | None = None
    headers: dict = field(default_factory=dict)
    expires: float = 0.0
    looked_up: float = 0.0  # when stream_url was found: YouTube now and then refuses older ones, so it's kept briefly
    available_at: float = 0.0  # YouTube makes some addresses wait a few seconds before they work (yt-dlp says until when)
    retries: int = 0
    error: str = ""


def _fmt(seconds: float | None) -> str:
    if seconds is None:
        return "live"
    s = int(max(0, seconds))
    h, rem = divmod(s, 3600)
    m, s = divmod(rem, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"


def _parse_time(text: str) -> float | None:
    """'83', '1:23' or '1:02:03' → seconds."""
    parts = text.strip().split(":")
    if not 1 <= len(parts) <= 3 or not all(p.strip().isdigit() for p in parts):
        return None
    total = 0
    for p in parts:
        total = total * 60 + int(p)
    return float(total)


def _source_name(info: dict) -> str:
    key = str(info.get("extractor_key") or info.get("ie_key") or info.get("extractor") or "")
    if key.lower().startswith("youtube"):
        return "YouTube"
    if key.lower().startswith("soundcloud"):
        return "SoundCloud"
    if key.lower().startswith("bandcamp"):
        return "Bandcamp"
    return key or "the web"


def _ydl_opts(**more) -> dict:
    opts = {
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,          # a video link that's also in a playlist is just that video
        "format": "bestaudio/best",
        "socket_timeout": 15,
        "default_search": "ytsearch",
        "skip_download": True,
        # YouTube needs a JavaScript runtime: Deno comes with yt-dlp[deno] (requirements.txt); Node 22+ works too.
        "js_runtimes": {"deno": {}, "node": {}},
    }
    if COOKIES_FILE and os.path.exists(COOKIES_FILE):
        opts["cookiefile"] = COOKIES_FILE
    opts.update(more)
    return opts


def _extract_now(target: str, **more) -> dict:
    with yt_dlp.YoutubeDL(_ydl_opts(**more)) as ydl:
        return ydl.extract_info(target, download=False)


async def _extract(target: str, **more) -> dict:
    if yt_dlp is None:
        raise MusicError("yt-dlp isn't installed in the bot's container — see README → Music.")
    try:
        info = await asyncio.get_running_loop().run_in_executor(None, lambda: _extract_now(target, **more))
    except Exception as e:  # yt-dlp's own errors say what YouTube said
        msg = re.sub(r"^ERROR:\s*(\[[^\]]+\]\s*)?([\w-]{11}:\s*)?", "", str(e).strip().splitlines()[0] if str(e).strip() else "")
        if re.search(r"confirm your age|age-restricted|inappropriate for some users", msg, re.I):
            msg = "it's age-restricted, and the bot has no YouTube sign-in for that (README → Music → Age-restricted)"
        raise MusicError(msg[:300] or "yt-dlp couldn't read that.") from None
    if not info:
        raise MusicError("Nothing found.")
    return info


def _thumb(info: dict) -> str | None:
    if info.get("thumbnail"):
        return info["thumbnail"]
    thumbs = info.get("thumbnails") or []
    return thumbs[-1].get("url") if thumbs and isinstance(thumbs[-1], dict) else None


def _track_from(info: dict, requester_id: int) -> Track:
    page = info.get("webpage_url") or info.get("original_url") or info.get("url") or ""
    if str(info.get("ie_key") or "").lower().startswith("youtube") and info.get("id") and not page.startswith("http"):
        page = f"https://www.youtube.com/watch?v={info['id']}"
    dur = info.get("duration")
    t = Track(title=str(info.get("title") or page or "Untitled")[:200], url=page, requester_id=requester_id,
              duration=float(dur) if dur else None, page_url=page if page.startswith("http") else None,
              source=_source_name(info), thumbnail=_thumb(info))
    if info.get("is_live"):
        t.duration = None
    _take_stream(t, info)
    return t


def _take_stream(t: Track, info: dict) -> None:
    """Keeps the direct audio address yt-dlp found (valid a few hours; YouTube's say until when). A playlist's entries
    (read quickly, without their audio) have only their page's address: nothing to keep yet."""
    has_audio = bool(info.get("formats") or info.get("format_id"))
    if not info.get("url") or not has_audio:
        return
    t.stream_url = info["url"]
    t.looked_up = time.time()
    t.available_at = float(info.get("available_at") or 0)
    t.headers = dict(info.get("http_headers") or {})
    try:
        expire = float(parse_qs(urlparse(t.stream_url).query).get("expire", ["0"])[0])
    except ValueError:
        expire = 0.0
    t.expires = (expire - 600) if expire else time.time() + 3 * 3600


async def _resolve(t: Track) -> None:
    """Finds the song's audio address now (for a Spotify song: finds it on YouTube first). One found in the last few
    minutes is used as is; YouTube says older ones last hours, but now and then refuses them."""
    if t.stream_url and time.time() < t.expires and time.time() - t.looked_up < FRESH_FOR:
        return
    info = await _extract(t.url)
    if info.get("entries") is not None:
        entries = [e for e in info["entries"] if e]
        if not entries:
            raise MusicError("nothing on YouTube matches it")
        info = entries[0]
    if not info.get("url"):
        raise MusicError("there's no audio to play")
    _take_stream(t, info)
    if not t.stream_url or time.time() - t.looked_up > 1:
        t.stream_url, t.headers, t.expires = info["url"], dict(info.get("http_headers") or {}), time.time() + 3 * 3600
        t.looked_up = time.time()
    if t.source != "Spotify":
        t.title = str(info.get("title") or t.title)[:200]
        t.page_url = info.get("webpage_url") or t.page_url
    if info.get("duration") and not info.get("is_live"):
        t.duration = float(info["duration"])
    t.thumbnail = t.thumbnail or _thumb(info)


SPOTIFY_RE = re.compile(r"(?:https?://open\.spotify\.com/(?:intl-[\w-]+/)?(?:embed/)?|spotify:)(track|album|playlist)[/:]([A-Za-z0-9]{10,40})")
_spotify_token = {"value": "", "until": 0.0}


def _spotify_song(name: str, artists: str, duration_ms, requester_id: int, link: str) -> Track:
    title = f"{artists} – {name}" if artists else name
    return Track(title=title[:200], url=f"ytsearch1:{artists} - {name} audio" if artists else f"ytsearch1:{name}",
                 requester_id=requester_id, duration=(duration_ms / 1000) if duration_ms else None,
                 page_url=link, source="Spotify")


async def _spotify_api(http: aiohttp.ClientSession, path: str) -> dict:
    if time.time() >= _spotify_token["until"]:
        auth = base64.b64encode(f"{SPOTIFY_ID}:{SPOTIFY_SECRET}".encode()).decode()
        async with http.post("https://accounts.spotify.com/api/token", data={"grant_type": "client_credentials"},
                             headers={"Authorization": f"Basic {auth}"}) as r:
            if r.status != 200:
                raise MusicError("Spotify didn't accept the bot's SPOTIFY_CLIENT_ID / SPOTIFY_CLIENT_SECRET.")
            j = await r.json()
        _spotify_token.update(value=j["access_token"], until=time.time() + int(j.get("expires_in", 3600)) - 60)
    url = path if path.startswith("http") else f"https://api.spotify.com/v1{path}"
    async with http.get(url, headers={"Authorization": f"Bearer {_spotify_token['value']}"}) as r:
        if r.status == 404:
            raise MusicError("Spotify can't find that. (Playlists made by Spotify itself aren't shared with apps any more — copy the songs into a playlist of your own.)")
        if r.status != 200:
            raise MusicError(f"Spotify answered {r.status}.")
        return await r.json()


async def _spotify_page(http: aiohttp.ClientSession, sid: str) -> tuple[str, str]:
    """A song's name and artists from its public page — for single songs without a Spotify app."""
    async with http.get(f"https://open.spotify.com/track/{sid}", headers={"User-Agent": "Mozilla/5.0", "Accept-Language": "en"}) as r:
        page = await r.text() if r.status == 200 else ""

    def meta(key: str) -> str:
        m = re.search(rf'<meta (?:property|name)="{re.escape(key)}" content="([^"]*)"', page)
        return html.unescape(m.group(1)).strip() if m else ""

    # The song's name, and its artists (their own tag; or the description, "Artist · Album · Song · 1987").
    name = meta("og:title")
    artists = meta("music:musician_description") or meta("og:description").split(" · ")[0]
    if not name:
        raise MusicError("couldn't read that Spotify song")
    return name, artists


async def _from_spotify(link: str, requester_id: int) -> tuple[list[Track], str | None]:
    m = SPOTIFY_RE.search(link)
    kind, sid = m.group(1), m.group(2)
    nice = f"https://open.spotify.com/{kind}/{sid}"
    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=20)) as http:
        if not (SPOTIFY_ID and SPOTIFY_SECRET):
            if kind != "track":
                raise MusicError("Spotify albums and playlists need a Spotify app for the bot (README → Music → Spotify). Single songs work without one.")
            name, artists = await _spotify_page(http, sid)
            return [_spotify_song(name, artists, None, requester_id, nice)], None
        artists_of = lambda t: ", ".join(a.get("name", "") for a in t.get("artists") or [])  # noqa: E731
        if kind == "track":
            t = await _spotify_api(http, f"/tracks/{sid}")
            return [_spotify_song(t["name"], artists_of(t), t.get("duration_ms"), requester_id, nice)], None
        if kind == "album":
            album = await _spotify_api(http, f"/albums/{sid}")
            items, page = list((album.get("tracks") or {}).get("items") or []), (album.get("tracks") or {}).get("next")
            while page and len(items) < MAX_ADD:
                j = await _spotify_api(http, page)
                items += j.get("items") or []
                page = j.get("next")
            songs = [_spotify_song(t["name"], artists_of(t), t.get("duration_ms"), requester_id,
                                   (t.get("external_urls") or {}).get("spotify") or nice) for t in items[:MAX_ADD] if t]
            return songs, album.get("name")
        pl = await _spotify_api(http, f"/playlists/{sid}?fields=name")
        items, page = [], f"/playlists/{sid}/tracks?limit=100&fields=items(track(name,artists(name),duration_ms,is_local,external_urls)),next"
        while page and len(items) < MAX_ADD:
            j = await _spotify_api(http, page)
            items += [it.get("track") for it in j.get("items") or [] if it.get("track") and not it["track"].get("is_local")]
            page = j.get("next")
        songs = [_spotify_song(t["name"], artists_of(t), t.get("duration_ms"), requester_id,
                               (t.get("external_urls") or {}).get("spotify") or nice) for t in items[:MAX_ADD]]
        return songs, pl.get("name")


def _is_url(text: str) -> bool:
    return bool(re.match(r"^https?://\S+$", text.strip()))


async def find(query: str, requester_id: int) -> tuple[list[Track], str | None]:
    """The songs a /music play means: (tracks, playlist name or None)."""
    q = query.strip()
    if SPOTIFY_RE.search(q):
        return await _from_spotify(q, requester_id)
    if _is_url(q):
        info = await _extract(q, extract_flat="in_playlist")
        if info.get("entries") is not None:
            tracks = [_track_from(e, requester_id) for e in info["entries"] if e and (e.get("url") or e.get("id"))]
            if not tracks:
                raise MusicError("that playlist has nothing in it that can be played")
            return tracks[:MAX_ADD], str(info.get("title") or "the playlist")
        return [_track_from(info, requester_id)], None
    info = await _extract(f"ytsearch1:{q}")
    entries = [e for e in info.get("entries") or [] if e]
    if not entries:
        raise MusicError(f"nothing on YouTube for “{q[:80]}”")
    return [_track_from(entries[0], requester_id)], None


async def search(query: str) -> list[dict]:
    info = await _extract(f"ytsearch5:{query.strip()}", extract_flat="in_playlist")
    return [e for e in info.get("entries") or [] if e and (e.get("url") or e.get("id"))]


# =========================
# Playing
# =========================

class Stream:
    """One song being played: ffmpeg turning its audio into the 20 ms PCM frames discord.py wants."""

    def __init__(self, track: Track, start: float = 0.0, guild_id: int = 0):
        self.track = track
        self.start = start
        self.guild_id = guild_id
        self.frames = 0
        # -rw_timeout: give up on a connection that stalls (15 s) instead of waiting forever. The mixer reads the
        # music on the same thread as the sounds, so a stalled stream would otherwise silence the whole bot.
        before = "-nostdin -rw_timeout 15000000 -reconnect 1 -reconnect_streamed 1 -reconnect_delay_max 5"
        if start > 0:
            before += f" -ss {start:.2f}"
        if track.headers:
            before += " -headers " + shlex.quote("".join(f"{k}: {v}\r\n" for k, v in track.headers.items()))
        self.source = discord.FFmpegPCMAudio(track.stream_url, before_options=before, options="-vn -loglevel error")

    @property
    def position(self) -> float:
        return self.start + self.frames * 0.02

    def read(self) -> bytes:
        data = self.source.read()
        if data:
            self.frames += 1
            if self.frames % 250 == 0 and _deps.get("mark_activity"):  # every 5 s: not idle
                try:
                    _deps["mark_activity"](self.guild_id)
                except Exception:
                    pass
        return data

    def cleanup(self) -> None:
        try:
            self.source.cleanup()
        except Exception:
            pass


class GuildMusic:
    def __init__(self, guild_id: int):
        self.guild_id = guild_id
        self.queue: collections.deque[Track] = collections.deque()
        self.now: Track | None = None
        self.stream: Stream | None = None
        self.paused = False
        self.paused_at = 0.0
        self.auto_paused = False  # paused because everyone left
        self.loop = "off"         # off | song | queue
        self.volume = float((_settings.get(str(guild_id)) or {}).get("volume", 1.0))
        self.votes: set[int] = set()
        self.text_channel_id: int | None = None
        self.np_message: discord.Message | None = None
        self.lock = asyncio.Lock()
        self.prefetching = False

    # ----- called from the audio thread (AudioMixer.read) -----
    def active(self) -> bool:
        return self.stream is not None and not self.paused

    def read_frame(self) -> bytes:
        s = self.stream
        if s is None or self.paused:
            return b""
        data = s.read()
        if not data:
            if self.stream is s:  # it ended (not swapped out by a skip or seek)
                self.stream = None
                if _loop:
                    _loop.call_soon_threadsafe(lambda: asyncio.ensure_future(self._ended(s)))
            return b""
        if self.volume != 1.0:
            data = audioop.mul(data, 2, self.volume)
        return data

    # ----- everything else runs on the bot's event loop -----
    @property
    def guild(self) -> discord.Guild | None:
        return _bot.get_guild(self.guild_id) if _bot else None

    def ensure_playing(self) -> bool:
        """Makes sure the voice connection is reading the mixer (it stops by itself whenever nothing's playing)."""
        guild = self.guild
        vc = guild.voice_client if guild else None
        if not vc or not vc.is_connected():
            return False
        mixer = _deps["get_mixer"](vc)
        mixer.music = self
        if self.active() and not vc.is_playing():
            try:
                vc.play(mixer.feed(), after=lambda e: e and log.warning("Mixer stopped with an error: %s", e))
            except discord.ClientException:
                pass  # it started meanwhile
        return True

    async def _start(self, t: Track, at: float = 0.0) -> bool:
        """Starts t at `at` seconds (the lock must be held). False, with t.error set, if it can't."""
        try:
            await _resolve(t)
        except MusicError as e:
            t.error = str(e)
            return False
        wait = t.available_at - time.time()
        if wait > 0:  # opened sooner, YouTube refuses it (403)
            await asyncio.sleep(min(wait, 30))
        s = Stream(t, at, self.guild_id)
        self.now, self.stream, self.paused, self.auto_paused = t, s, False, False
        self.ensure_playing()
        return True

    async def _ended(self, s: Stream) -> None:
        s.cleanup()
        t = s.track
        if t is not self.now:
            return
        # Over far too soon (an address that expired, or the connection dropping): carry on from there, twice at most.
        early = s.frames < 25 or (t.duration and s.position < t.duration - 5)
        if early and t.retries < 2:
            t.retries += 1
            t.stream_url = None
            async with self.lock:
                if self.stream is None and self.now is t and await self._start(t, s.position if s.frames >= 25 else s.start):
                    return
        if early and s.frames < 25:
            await self.say(f"⚠️ Couldn't play **{discord.utils.escape_markdown(t.title)}**{': ' + t.error if t.error else ''} — skipping.")
        await self.next(finished=t)

    async def next(self, finished: Track | None = None, skipped: bool = False) -> None:
        """Plays what's next in the queue (after `finished`, which the loop setting may put back)."""
        async with self.lock:
            if self.stream is not None:
                return
            if finished is not None:
                finished.retries, finished.error = 0, ""
                if self.loop == "song" and not skipped:
                    self.queue.appendleft(finished)
                elif self.loop == "queue":
                    self.queue.append(finished)
            self.now, self.votes = None, set()
            while self.queue:
                t = self.queue.popleft()
                if await self._start(t):
                    await self.announce()
                    return
                await self.say(f"⚠️ Couldn't play **{discord.utils.escape_markdown(t.title)}**: {t.error} — skipping.")
            await self.clear_np()

    async def _prefetch(self) -> None:
        """Looks up the next song's audio near the end of this one, so it starts without a gap."""
        try:
            if self.queue:
                await _resolve(self.queue[0])
        except MusicError:
            pass  # found out properly when its turn comes
        finally:
            self.prefetching = False

    def maybe_prefetch(self) -> None:
        t = self.now
        if not (self.active() and t and t.duration and self.queue) or self.prefetching:
            return
        nxt = self.queue[0]
        fresh = nxt.stream_url and time.time() - nxt.looked_up < FRESH_FOR
        if t.duration - self.position < PREFETCH_AT and not fresh:
            self.prefetching = True
            asyncio.ensure_future(self._prefetch())

    async def skip(self) -> Track | None:
        """Ends this song; the next one starts in the background (looking it up can take a few seconds)."""
        async with self.lock:
            s, t = self.stream, self.now
            self.stream = None
            if s:
                s.cleanup()
            self.paused = False
        asyncio.ensure_future(self.next(finished=t, skipped=True))
        return t

    async def stop(self) -> None:
        async with self.lock:
            self.queue.clear()
            s, self.stream, self.now = self.stream, None, None
            self.paused, self.auto_paused, self.votes = False, False, set()
            if s:
                s.cleanup()
        await self.clear_np()

    async def pause(self, auto: bool = False) -> bool:
        if not self.stream or self.paused:
            return False
        self.paused, self.paused_at, self.auto_paused = True, time.time(), auto
        await self.refresh_np()
        return True

    async def resume(self) -> bool:
        if not self.paused:
            return False
        failed = None
        async with self.lock:
            s = self.stream
            self.paused = self.auto_paused = False
            # Paused for over a minute: the connection to the site has likely closed — start again from the same spot.
            if s and time.time() - self.paused_at > 60:
                self.stream = None
                s.cleanup()
                if not await self._start(s.track, s.position):
                    failed = s.track
            self.ensure_playing()
        if failed:
            await self.say(f"⚠️ Couldn't carry on with **{discord.utils.escape_markdown(failed.title)}**: {failed.error}")
            await self.next(finished=None)
        await self.refresh_np()
        return True

    async def seek(self, to: float) -> bool:
        async with self.lock:
            s = self.stream
            if not s:
                return False
            self.stream = None
            s.cleanup()
            if await self._start(s.track, to):
                return True
        await self.next(finished=None)
        return False

    @property
    def position(self) -> float:
        return self.stream.position if self.stream else 0.0

    def set_volume(self, v: float) -> None:
        self.volume = v
        _settings.setdefault(str(self.guild_id), {})["volume"] = v
        _save_settings()

    # ----- messages -----
    async def say(self, text: str, **kw) -> discord.Message | None:
        ch = _bot.get_channel(self.text_channel_id) if (_bot and self.text_channel_id) else None
        if not ch:
            return None
        try:
            return await ch.send(text or None, **kw)
        except discord.HTTPException as e:
            log.info("Couldn't post in %s: %s", ch, e)
            return None

    def now_embed(self, progress: bool = False) -> discord.Embed:
        t = self.now
        if not t:
            return discord.Embed(description="Nothing playing.", color=EMBED_COLOR)
        e = discord.Embed(title=t.title[:256], url=t.page_url, color=EMBED_COLOR)
        e.set_author(name="⏸ Paused" if self.paused else "🎵 Now playing")
        if progress and t.duration:
            pos = min(self.position, t.duration)
            n = 18
            done = int(n * pos / t.duration) if t.duration else 0
            e.description = f"`{_fmt(pos)}` {'▬' * done}🔘{'▬' * (n - done)} `{_fmt(t.duration)}`"
        e.add_field(name="Length", value=_fmt(t.duration))
        e.add_field(name="Asked for by", value=f"<@{t.requester_id}>")
        e.add_field(name="From", value=t.source + (" (played from YouTube)" if t.source == "Spotify" else ""))
        e.set_footer(text=f"{len(self.queue)} up next · loop: {self.loop} · volume {round(self.volume * 100)}%")
        if t.thumbnail:
            e.set_thumbnail(url=t.thumbnail)
        return e

    async def announce(self) -> None:
        """Posts "Now playing" (with buttons) where music was last asked for, replacing the last one."""
        await self.clear_np()
        self.np_message = await self.say("", embed=self.now_embed(), view=NowPlayingView(self),
                                         allowed_mentions=discord.AllowedMentions.none())

    async def refresh_np(self) -> None:
        if self.np_message and self.now:
            try:
                await self.np_message.edit(embed=self.now_embed(), view=NowPlayingView(self))
            except discord.HTTPException:
                pass

    async def clear_np(self) -> None:
        if self.np_message:
            try:
                await self.np_message.delete()
            except discord.HTTPException:
                pass
            self.np_message = None


def music_for(guild_id: int) -> GuildMusic:
    gm = players.get(guild_id)
    if gm is None:
        gm = players[guild_id] = GuildMusic(guild_id)
    return gm


# =========================
# Who may do what
# =========================

def _listeners(vc) -> list[discord.Member]:
    ch = getattr(vc, "channel", None)
    return [m for m in ch.members if not m.bot] if ch else []


def _manager(member) -> bool:
    perms = getattr(member, "guild_permissions", None)
    return bool(perms and perms.manage_guild)


def _channel_problem(interaction: discord.Interaction) -> str | None:
    """Why this person can't control the music from where they are (or None): they need to be in voice, and in the
    bot's channel if anyone's listening there."""
    member = interaction.user
    voice = getattr(member, "voice", None)
    if not voice or not voice.channel:
        return "Join a voice channel first."
    vc = interaction.guild.voice_client if interaction.guild else None
    if vc and vc.channel and vc.channel.id != voice.channel.id and _listeners(vc):
        return f"I'm playing in {vc.channel.mention} — join that channel to control the music."
    return None


def _alone(interaction: discord.Interaction) -> bool:
    vc = interaction.guild.voice_client if interaction.guild else None
    others = [m for m in _listeners(vc) if m.id != interaction.user.id]
    return not others


async def _reply(interaction: discord.Interaction, text: str = "", *, ephemeral: bool = True, **kw) -> None:
    kw.setdefault("allowed_mentions", discord.AllowedMentions.none())
    if interaction.response.is_done():
        await interaction.followup.send(text or None, ephemeral=ephemeral, **kw)
    else:
        await interaction.response.send_message(text or None, ephemeral=ephemeral, **kw)


def _esc(text: str) -> str:
    return discord.utils.escape_markdown(text)


# =========================
# Actions (shared by the commands and the buttons)
# =========================

async def do_add(interaction: discord.Interaction, query: str, play_next: bool = False) -> None:
    guild = interaction.guild
    problem = _channel_problem(interaction)  # before answering, so this stays between the bot and them
    if problem:
        return await _reply(interaction, problem)
    if not interaction.response.is_done():
        await interaction.response.defer(thinking=True)  # looking songs up takes a few seconds
    gm = music_for(guild.id)
    if len(gm.queue) >= MAX_QUEUE:
        return await _reply(interaction, f"The queue's full ({MAX_QUEUE} songs).")
    try:
        tracks, playlist = await find(query, interaction.user.id)
    except MusicError as e:
        return await _reply(interaction, f"❌ {e}")
    tracks = tracks[: MAX_QUEUE - len(gm.queue)]
    vc = await _deps["ensure_voice"](guild, interaction.user.voice.channel)
    if not vc:
        return await _reply(interaction, "Couldn't join your voice channel — check my Connect / Speak permissions.")
    gm.text_channel_id = interaction.channel_id
    if play_next:
        gm.queue.extendleft(reversed(tracks))
    else:
        gm.queue.extend(tracks)
    idle = gm.stream is None and gm.now is None
    if idle:
        await gm.next()
    elif gm.auto_paused:
        await gm.resume()
    if playlist:
        text = f"➕ Added **{len(tracks)}** songs from **{_esc(playlist)}**" + (" to play next." if play_next else ".")
    elif idle and gm.now is tracks[0]:
        text = f"▶️ Playing **{_esc(tracks[0].title)}** ({_fmt(tracks[0].duration)})."
    elif idle:
        text = f"❌ Couldn't play **{_esc(tracks[0].title)}**: {tracks[0].error or 'unknown problem'}"
    else:
        pos = 1 if play_next else len(gm.queue)
        text = f"➕ Added **{_esc(tracks[0].title)}** ({_fmt(tracks[0].duration)}) — #{pos} in the queue."
    await _reply(interaction, text, ephemeral=False)


async def do_skip(interaction: discord.Interaction) -> None:
    gm = players.get(interaction.guild_id)
    if not gm or not gm.now:
        return await _reply(interaction, "Nothing's playing.")
    problem = _channel_problem(interaction)
    if problem:
        return await _reply(interaction, problem)
    t = gm.now
    vc = interaction.guild.voice_client
    listeners = _listeners(vc)
    # Whoever asked for it, or a server manager, skips at once; anyone else votes (half the channel, rounded up).
    if interaction.user.id != t.requester_id and not _manager(interaction.user) and len(listeners) > 1:
        gm.votes.add(interaction.user.id)
        gm.votes &= {m.id for m in listeners}
        need = math.ceil(len(listeners) / 2)
        if len(gm.votes) < need:
            return await _reply(interaction, f"🗳️ Vote to skip **{_esc(t.title)}**: {len(gm.votes)}/{need}.", ephemeral=False)
    await gm.skip()
    await _reply(interaction, f"⏭️ Skipped **{_esc(t.title)}**.", ephemeral=False)


async def do_pause(interaction: discord.Interaction) -> None:
    gm = players.get(interaction.guild_id)
    problem = _channel_problem(interaction)
    if problem:
        return await _reply(interaction, problem)
    if not gm or not gm.now:
        return await _reply(interaction, "Nothing's playing.")
    if gm.paused:
        return await _reply(interaction, "It's already paused — `/music resume` to carry on.")
    await gm.pause()
    await _reply(interaction, f"⏸️ Paused by {interaction.user.mention}.", ephemeral=False)


async def do_resume(interaction: discord.Interaction) -> None:
    gm = players.get(interaction.guild_id)
    problem = _channel_problem(interaction)
    if problem:
        return await _reply(interaction, problem)
    if not gm or not gm.now:
        return await _reply(interaction, "Nothing's playing — `/music play` something.")
    if not gm.paused:
        return await _reply(interaction, "It's not paused.")
    if not interaction.response.is_done():
        await interaction.response.defer(thinking=True)  # joining voice, and maybe looking the song up again
    # Back to wherever the person is (the bot may have gone to the AFK channel when everyone left).
    vc = await _deps["ensure_voice"](interaction.guild, interaction.user.voice.channel)
    if not vc:
        return await _reply(interaction, "Couldn't join your voice channel.")
    await gm.resume()
    await _reply(interaction, f"▶️ Carrying on with **{_esc(gm.now.title)}**." if gm.now else "▶️ Carrying on.", ephemeral=False)


async def do_stop(interaction: discord.Interaction) -> None:
    gm = players.get(interaction.guild_id)
    if not gm or (not gm.now and not gm.queue):
        return await _reply(interaction, "Nothing's playing.")
    problem = _channel_problem(interaction)
    if problem:
        return await _reply(interaction, problem)
    if not _manager(interaction.user) and not _alone(interaction):
        return await _reply(interaction, "Stopping the music for everyone takes **Manage Server** — or `/music skip` to vote this song off.")
    await gm.stop()
    await _reply(interaction, f"⏹️ Music stopped and the queue cleared by {interaction.user.mention}.", ephemeral=False)


async def do_loop(interaction: discord.Interaction, mode: str | None = None) -> None:
    gm = players.get(interaction.guild_id)
    problem = _channel_problem(interaction)
    if problem:
        return await _reply(interaction, problem)
    if not gm or not gm.now:
        return await _reply(interaction, "Nothing's playing.")
    order = ["off", "song", "queue"]
    gm.loop = mode or order[(order.index(gm.loop) + 1) % 3]
    await gm.refresh_np()
    say = {"off": "➡️ Not looping.", "song": "🔂 Looping this song.", "queue": "🔁 Looping the queue."}[gm.loop]
    await _reply(interaction, say, ephemeral=False)


async def do_shuffle(interaction: discord.Interaction) -> None:
    gm = players.get(interaction.guild_id)
    problem = _channel_problem(interaction)
    if problem:
        return await _reply(interaction, problem)
    if not gm or len(gm.queue) < 2:
        return await _reply(interaction, "There's nothing to shuffle.")
    items = list(gm.queue)
    random.shuffle(items)
    gm.queue = collections.deque(items)
    await gm.refresh_np()
    await _reply(interaction, f"🔀 Shuffled {len(items)} songs.", ephemeral=False)


def queue_embed(gm: GuildMusic, page: int) -> tuple[discord.Embed, int]:
    pages = max(1, math.ceil(len(gm.queue) / QUEUE_PAGE))
    page = max(0, min(page, pages - 1))
    e = discord.Embed(title="🎶 Queue", color=EMBED_COLOR)
    if gm.now:
        e.description = f"**Now:** [{_esc(gm.now.title)}]({gm.now.page_url}) · {_fmt(gm.position)} / {_fmt(gm.now.duration)}" if gm.now.page_url \
            else f"**Now:** {_esc(gm.now.title)} · {_fmt(gm.position)} / {_fmt(gm.now.duration)}"
    rows = []
    for i, t in enumerate(list(gm.queue)[page * QUEUE_PAGE:(page + 1) * QUEUE_PAGE], start=page * QUEUE_PAGE + 1):
        rows.append(f"`{i}.` {_esc(t.title[:80])} · {_fmt(t.duration)} · <@{t.requester_id}>")
    e.add_field(name="Up next", value="\n".join(rows) or "Nothing — `/music play` to add something.", inline=False)
    total = sum(t.duration or 0 for t in gm.queue)
    e.set_footer(text=f"Page {page + 1}/{pages} · {len(gm.queue)} songs · {_fmt(total)} · loop: {gm.loop}")
    return e, page


class QueueView(discord.ui.View):
    def __init__(self, gm: GuildMusic, page: int):
        super().__init__(timeout=300)
        self.gm, self.page = gm, page

    async def _show(self, interaction: discord.Interaction, page: int):
        e, self.page = queue_embed(self.gm, page)
        await interaction.response.edit_message(embed=e, view=self)

    @discord.ui.button(label="◀", style=discord.ButtonStyle.secondary)
    async def prev(self, interaction: discord.Interaction, _):
        await self._show(interaction, self.page - 1)

    @discord.ui.button(label="▶", style=discord.ButtonStyle.secondary)
    async def nxt(self, interaction: discord.Interaction, _):
        await self._show(interaction, self.page + 1)


async def do_queue(interaction: discord.Interaction, page: int = 1) -> None:
    gm = music_for(interaction.guild_id)
    e, p = queue_embed(gm, page - 1)
    await _reply(interaction, embed=e, view=QueueView(gm, p) if len(gm.queue) > QUEUE_PAGE else discord.utils.MISSING)


class NowPlayingView(discord.ui.View):
    """The buttons under "Now playing". They work like the commands, with the same rules."""

    def __init__(self, gm: GuildMusic):
        super().__init__(timeout=None)
        self.gm = gm
        self.toggle.label = "Resume" if gm.paused else "Pause"
        self.toggle.emoji = "▶️" if gm.paused else "⏸️"
        self.loop_btn.label = {"off": "Loop: off", "song": "Loop: song", "queue": "Loop: queue"}[gm.loop]

    @discord.ui.button(label="Pause", emoji="⏸️", style=discord.ButtonStyle.secondary)
    async def toggle(self, interaction: discord.Interaction, _):
        await (do_resume(interaction) if self.gm.paused else do_pause(interaction))

    @discord.ui.button(label="Skip", emoji="⏭️", style=discord.ButtonStyle.primary)
    async def skip_btn(self, interaction: discord.Interaction, _):
        await do_skip(interaction)

    @discord.ui.button(label="Stop", emoji="⏹️", style=discord.ButtonStyle.danger)
    async def stop_btn(self, interaction: discord.Interaction, _):
        await do_stop(interaction)

    @discord.ui.button(label="Loop: off", emoji="🔁", style=discord.ButtonStyle.secondary)
    async def loop_btn(self, interaction: discord.Interaction, _):
        await do_loop(interaction)

    @discord.ui.button(label="Queue", emoji="📜", style=discord.ButtonStyle.secondary)
    async def queue_btn(self, interaction: discord.Interaction, _):
        await do_queue(interaction)


class SearchSelect(discord.ui.Select):
    def __init__(self, results: list[dict], play_next: bool):
        options = []
        for i, r in enumerate(results[:5]):
            dur = _fmt(float(r["duration"])) if r.get("duration") else "?"
            options.append(discord.SelectOption(label=str(r.get("title") or "Untitled")[:100], value=str(i),
                                                description=f"{r.get('channel') or r.get('uploader') or ''} · {dur}"[:100]))
        super().__init__(placeholder="Pick a song to add", options=options)
        self.results, self.play_next = results, play_next

    async def callback(self, interaction: discord.Interaction):
        r = self.results[int(self.values[0])]
        url = r.get("url") if str(r.get("url", "")).startswith("http") else f"https://www.youtube.com/watch?v={r.get('id')}"
        self.view.stop()
        await interaction.response.edit_message(content=f"Adding **{_esc(str(r.get('title') or 'it'))}**…", view=None)
        await do_add(interaction, url, self.play_next)


# =========================
# The /music commands
# =========================

group = app_commands.Group(name="music", description="Play music in your voice channel.", guild_only=True)


@group.command(name="play", description="Play a song or playlist: a link (YouTube, Spotify, SoundCloud…) or words to search YouTube.")
@app_commands.describe(query="A link, or what to search YouTube for", next="Put it at the front of the queue")
async def cmd_play(interaction: discord.Interaction, query: str, next: bool = False):
    await do_add(interaction, query, next)


@group.command(name="search", description="Search YouTube and pick from the top 5.")
@app_commands.describe(query="What to search for", next="Put it at the front of the queue")
async def cmd_search(interaction: discord.Interaction, query: str, next: bool = False):
    problem = _channel_problem(interaction)
    if problem:
        return await _reply(interaction, problem)
    await interaction.response.defer(thinking=True, ephemeral=True)
    try:
        results = await search(query)
    except MusicError as e:
        return await _reply(interaction, f"❌ {e}")
    if not results:
        return await _reply(interaction, "Nothing found — try other words.")
    view = discord.ui.View(timeout=120)
    view.add_item(SearchSelect(results, next))
    await _reply(interaction, f"Results for **{_esc(query[:80])}**:", view=view)


@group.command(name="skip", description="Skip this song (whoever asked for it skips at once; others vote).")
async def cmd_skip(interaction: discord.Interaction):
    await do_skip(interaction)


@group.command(name="skipto", description="Jump to a song in the queue, skipping the ones before it.")
@app_commands.describe(position="Its number in /music queue")
async def cmd_skipto(interaction: discord.Interaction, position: app_commands.Range[int, 1, MAX_QUEUE]):
    gm = players.get(interaction.guild_id)
    problem = _channel_problem(interaction)
    if problem:
        return await _reply(interaction, problem)
    if not gm or position > len(gm.queue):
        return await _reply(interaction, "There's no song at that number in the queue.")
    if not _manager(interaction.user) and not _alone(interaction):
        return await _reply(interaction, "Jumping ahead for everyone takes **Manage Server** (or being the only one listening).")
    for _ in range(position - 1):
        gm.queue.popleft()
    t = gm.queue[0]
    await gm.skip()
    await _reply(interaction, f"⏭️ Jumped to **{_esc(t.title)}**.", ephemeral=False)


@group.command(name="pause", description="Pause the music.")
async def cmd_pause(interaction: discord.Interaction):
    await do_pause(interaction)


@group.command(name="resume", description="Carry on with the music.")
async def cmd_resume(interaction: discord.Interaction):
    await do_resume(interaction)


@group.command(name="stop", description="Stop the music and clear the queue (Manage Server, or if you're the only one listening).")
async def cmd_stop(interaction: discord.Interaction):
    await do_stop(interaction)


@group.command(name="queue", description="Show what's playing and what's next.")
@app_commands.describe(page="Which page")
async def cmd_queue(interaction: discord.Interaction, page: app_commands.Range[int, 1, 100] = 1):
    await do_queue(interaction, page)


@group.command(name="nowplaying", description="Show the song that's playing, and how far along it is.")
async def cmd_nowplaying(interaction: discord.Interaction):
    gm = players.get(interaction.guild_id)
    if not gm or not gm.now:
        return await _reply(interaction, "Nothing's playing.")
    await _reply(interaction, embed=gm.now_embed(progress=True), ephemeral=False)


@group.command(name="shuffle", description="Shuffle the queue.")
async def cmd_shuffle(interaction: discord.Interaction):
    await do_shuffle(interaction)


@group.command(name="loop", description="Loop this song, the whole queue, or nothing.")
@app_commands.describe(mode="What to loop")
@app_commands.choices(mode=[app_commands.Choice(name="Off", value="off"), app_commands.Choice(name="This song", value="song"),
                            app_commands.Choice(name="The whole queue", value="queue")])
async def cmd_loop(interaction: discord.Interaction, mode: app_commands.Choice[str]):
    await do_loop(interaction, mode.value)


@group.command(name="remove", description="Take a song out of the queue (yours — or any, with Manage Server).")
@app_commands.describe(position="Its number in /music queue")
async def cmd_remove(interaction: discord.Interaction, position: app_commands.Range[int, 1, MAX_QUEUE]):
    gm = players.get(interaction.guild_id)
    if not gm or position > len(gm.queue):
        return await _reply(interaction, "There's no song at that number in the queue.")
    t = gm.queue[position - 1]
    if t.requester_id != interaction.user.id and not _manager(interaction.user):
        return await _reply(interaction, "You can only take out songs you asked for.")
    del gm.queue[position - 1]
    await _reply(interaction, f"🗑️ Took **{_esc(t.title)}** out of the queue.", ephemeral=False)


@group.command(name="move", description="Move a song to a different place in the queue.")
@app_commands.describe(position="Its number now", to="Where it should go")
async def cmd_move(interaction: discord.Interaction, position: app_commands.Range[int, 1, MAX_QUEUE], to: app_commands.Range[int, 1, MAX_QUEUE]):
    gm = players.get(interaction.guild_id)
    problem = _channel_problem(interaction)
    if problem:
        return await _reply(interaction, problem)
    if not gm or position > len(gm.queue):
        return await _reply(interaction, "There's no song at that number in the queue.")
    items = list(gm.queue)
    t = items.pop(position - 1)
    items.insert(min(to, len(items) + 1) - 1, t)
    gm.queue = collections.deque(items)
    await _reply(interaction, f"↕️ Moved **{_esc(t.title)}** to #{items.index(t) + 1}.", ephemeral=False)


@group.command(name="clear", description="Empty the queue (the song playing carries on).")
async def cmd_clear(interaction: discord.Interaction):
    gm = players.get(interaction.guild_id)
    if not gm or not gm.queue:
        return await _reply(interaction, "The queue's already empty.")
    mine = all(t.requester_id == interaction.user.id for t in gm.queue)
    if not mine and not _manager(interaction.user) and not _alone(interaction):
        return await _reply(interaction, "Clearing other people's songs takes **Manage Server** — `/music remove` takes out your own.")
    n = len(gm.queue)
    gm.queue.clear()
    await gm.refresh_np()
    await _reply(interaction, f"🧹 Cleared {n} songs from the queue.", ephemeral=False)


@group.command(name="seek", description="Jump to a moment in this song, e.g. 1:30.")
@app_commands.describe(at="Like 90, 1:30 or 1:02:03")
async def cmd_seek(interaction: discord.Interaction, at: str):
    gm = players.get(interaction.guild_id)
    problem = _channel_problem(interaction)
    if problem:
        return await _reply(interaction, problem)
    if not gm or not gm.now or not gm.stream:
        return await _reply(interaction, "Nothing's playing.")
    to = _parse_time(at)
    if to is None:
        return await _reply(interaction, "Give a time like 90, 1:30 or 1:02:03.")
    if gm.now.duration is None:
        return await _reply(interaction, "You can't jump around in a live stream.")
    if to >= gm.now.duration:
        return await _reply(interaction, f"This song is only {_fmt(gm.now.duration)} long.")
    await interaction.response.defer(thinking=True)
    ok = await gm.seek(to)
    await _reply(interaction, f"⏩ Jumped to {_fmt(to)}." if ok else "❌ Couldn't jump there — moved on to the next song.", ephemeral=False)


@group.command(name="volume", description="Music volume, 0–200% (sounds keep their own; /volume sets the bot's overall).")
@app_commands.describe(percent="0 to 200")
async def cmd_volume(interaction: discord.Interaction, percent: app_commands.Range[int, 0, 200]):
    problem = _channel_problem(interaction)
    if problem:
        return await _reply(interaction, problem)
    gm = music_for(interaction.guild_id)
    gm.set_volume(percent / 100)
    await gm.refresh_np()
    await _reply(interaction, f"🔊 Music volume: {percent}%.", ephemeral=False)


# =========================
# Wiring
# =========================

async def _on_voice_state_update(member: discord.Member, before: discord.VoiceState, after: discord.VoiceState):
    gm = players.get(member.guild.id)
    if not gm:
        return
    if _bot and member.id == _bot.user.id:
        if after.channel is None and (gm.now or gm.queue):  # disconnected (/leave, the idle timeout, kicked)
            await gm.stop()
        return
    vc = member.guild.voice_client
    if gm.now and not gm.paused and vc and vc.channel and not _listeners(vc):
        await gm.pause(auto=True)
        await gm.say("⏸️ Everyone left, so the music's paused — `/music resume` (or `/music play`) to carry on.")


@tasks.loop(seconds=1)
async def _watchdog():
    # The voice connection stops reading the mixer whenever it runs dry (between songs, while paused, after /stop):
    # this starts it again for any music that should be playing. ensure_playing() does the same right away; this
    # covers the moment a song starts just as the connection was stopping.
    for gm in list(players.values()):
        if gm.active():
            try:
                gm.ensure_playing()
                gm.maybe_prefetch()
            except Exception as e:
                log.debug("watchdog: %s", e)


async def _on_ready():
    global _loop
    _loop = asyncio.get_running_loop()
    if not _watchdog.is_running():
        _watchdog.start()


def setup(bot, *, get_mixer, ensure_voice, mark_activity) -> None:
    """Adds /music to the bot. get_mixer(vc) → the AudioMixer (it reads `mixer.music`), ensure_voice(guild, channel)
    → voice client or None, mark_activity(guild_id) keeps the idle timeout from disconnecting during music."""
    global _bot
    _bot = bot
    _deps.update(get_mixer=get_mixer, ensure_voice=ensure_voice, mark_activity=mark_activity)
    bot.tree.add_command(group)
    bot.add_listener(_on_voice_state_update, "on_voice_state_update")
    bot.add_listener(_on_ready, "on_ready")
    if yt_dlp is None:
        log.warning("yt-dlp isn't installed: /music won't be able to find songs (README → Music).")
