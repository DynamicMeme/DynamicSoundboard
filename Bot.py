from __future__ import annotations

import os
import json
import math
import threading
import asyncio
import audioop  # NOTE: deprecated in Python 3.11, removed in 3.13. If you upgrade
                # past 3.12, install the `audioop-lts` package from PyPI to keep
                # the same import path working.
import hashlib
import io
import logging
import re
import shutil
import zipfile
import tempfile
import subprocess
import time
from pathlib import Path
from datetime import datetime, timezone
from typing import Optional

import discord
from discord.ext import commands, tasks
from discord import app_commands
from dotenv import load_dotenv

# =========================
# Logging
# =========================

logging.basicConfig(
    level=os.getenv("LOG_LEVEL", "INFO").upper(),
    format="%(asctime)s [%(levelname)s] %(name)s: %(message)s",
)
log = logging.getLogger("soundboard")

# =========================
# Config & setup
# =========================

load_dotenv()
TOKEN = os.getenv("DISCORD_BOT_TOKEN")

SOUNDS_DIR = Path("sounds")

CONFIG_FILE = Path("sounds.json")
ENTRY_SOUNDS_FILE = Path("entry_sounds.json")
LEAVE_SOUNDS_FILE = Path("leave_sounds.json")        # user_id -> sound name (plays when user leaves voice)

FAVORITES_FILE = Path("favorites.json")              # user_id -> [sound names]
ALIASES_FILE = Path("aliases.json")                  # alias name -> canonical sound name
SOUND_COOLDOWNS_FILE = Path("sound_cooldowns.json")  # sound name -> seconds
USER_PLAY_COOLDOWN_FILE = Path("user_play_cooldowns.json")  # guild_id -> seconds (per-user spam guard)
IDLE_TIMEOUT_FILE = Path("idle_timeouts.json")       # guild_id -> minutes (0 disables)
MAX_DURATION_FILE = Path("max_sound_duration.json")  # guild_id -> seconds (0 disables the cap)
ENTRY_LEAVE_COOLDOWN_FILE = Path("entry_leave_cooldowns.json")  # guild_id -> seconds (0 disables)
ACHIEVEMENTS_FILE = Path("achievements.json")        # user_id -> [unlocked codes]
TRASH_META_FILE = Path("trash_meta.json")            # sound name -> {filename, deleted_at, ...}

# Append-only logs
PLAY_HISTORY_FILE = Path("play_history.jsonl")       # one JSON per line
AUDIT_FILE = Path("audit.jsonl")                     # one JSON per line

TRASH_DIR = Path("sounds") / ".trash"

SOUNDBOARD_CHANNELS_FILE = Path("soundboard_channels.json")
SOUNDBOARD_MESSAGES_FILE = Path("soundboard_messages.json")
SOUNDBOARD_INDEX_FILE = Path("soundboard_index_messages.json")
SOUNDBOARD_OPTIONS_FILE = Path("soundboard_options.json")

BACKUP_CHANNELS_FILE = Path("backup_channels.json")
VOLUME_FILE = Path("volumes.json")
SOUND_VOLUMES_FILE = Path("sound_volumes.json")
SOUND_CATEGORIES_FILE = Path("sound_categories.json")

CATEGORIES_FILE = Path("categories.json")
# Analytics / metadata
SOUND_STATS_FILE = Path("sound_stats.json")        # sound -> count
USER_STATS_FILE = Path("user_sound_stats.json")    # user_id -> {sound -> count}
SOUNDS_META_FILE = Path("sounds_meta.json")        # sound -> {"added_at": iso}

ALLOWED_EXTENSIONS = {".mp3", ".wav", ".ogg"}
PAGE_SIZE = 20
MAX_SOUND_NAME_LEN = 64

# Characters disallowed anywhere in a sound name. Covers POSIX and Windows
# path separators, Windows-reserved characters, and ASCII control bytes.
_INVALID_NAME_CHARS_RE = re.compile(r'[\x00-\x1f\\/<>:"|?*]')


def is_valid_sound_name(name: str) -> bool:
    """Validate a user-supplied sound name.

    Rejects path separators, ".." traversal, names that are themselves "."
    or "..", names starting with "." (hidden files), Windows-reserved
    characters, control bytes, and overlong names.
    """
    if not name:
        return False
    if len(name) > MAX_SOUND_NAME_LEN:
        return False
    if name in {".", ".."} or name.startswith("."):
        return False
    if ".." in name:
        return False
    if _INVALID_NAME_CHARS_RE.search(name):
        return False
    return True


SOUNDS_DIR.mkdir(exist_ok=True)


# =========================
# JSON helpers
# =========================

def _atomic_write_text(path: Path, text: str) -> None:
    """Write text to `path` atomically.

    Writes to a sibling temp file, fsyncs, then os.replace()s into place.
    Prevents truncated/empty JSON if the process is killed mid-write.
    """
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    try:
        with tmp.open("w", encoding="utf-8") as f:
            f.write(text)
            f.flush()
            try:
                os.fsync(f.fileno())
            except OSError:
                # fsync isn't always supported (e.g. some network FS); best effort.
                pass
        os.replace(tmp, path)
    finally:
        # If os.replace succeeded, tmp is gone. If it failed, clean up.
        try:
            if tmp.exists():
                tmp.unlink()
        except Exception:
            pass


def load_json_dict(path: Path) -> dict:
    if path.exists():
        try:
            with path.open("r", encoding="utf-8") as f:
                data = json.load(f)
                return data if isinstance(data, dict) else {}
        except json.JSONDecodeError:
            return {}
    return {}


def save_json_dict(path: Path, data: dict) -> None:
    _atomic_write_text(path, json.dumps(data, indent=2))

def load_json_any(path: Path):
    """Load JSON and return the parsed value (dict/list/str/etc)."""
    if path.exists():
        try:
            with path.open("r", encoding="utf-8") as f:
                return json.load(f)
        except json.JSONDecodeError:
            return None
    return None



def load_sounds() -> dict[str, str]:
    data = load_json_dict(CONFIG_FILE)
    cleaned: dict[str, str] = {}
    for k, v in data.items():
        if isinstance(k, str) and isinstance(v, str):
            cleaned[k] = v
    return cleaned


def save_sounds(sounds_dict: dict[str, str]) -> None:
    save_json_dict(CONFIG_FILE, sounds_dict)


def load_entry_sounds() -> dict[str, str]:
    data = load_json_dict(ENTRY_SOUNDS_FILE)
    cleaned: dict[str, str] = {}
    for k, v in data.items():
        if isinstance(k, str) and isinstance(v, str):
            cleaned[k] = v
    return cleaned


def save_entry_sounds(entry_sounds_dict: dict[str, str]) -> None:
    save_json_dict(ENTRY_SOUNDS_FILE, entry_sounds_dict)


def load_soundboard_channels() -> dict[str, int]:
    raw = load_json_dict(SOUNDBOARD_CHANNELS_FILE)
    cleaned: dict[str, int] = {}
    for k, v in raw.items():
        try:
            cleaned[str(k)] = int(v)
        except (TypeError, ValueError):
            continue
    return cleaned


def save_soundboard_channels(channels: dict[str, int]) -> None:
    save_json_dict(SOUNDBOARD_CHANNELS_FILE, channels)


def load_soundboard_messages() -> dict[str, list[int]]:
    raw = load_json_dict(SOUNDBOARD_MESSAGES_FILE)
    cleaned: dict[str, list[int]] = {}
    for k, v in raw.items():
        gid = str(k)
        if isinstance(v, list):
            ids: list[int] = []
            for x in v:
                try:
                    ids.append(int(x))
                except (TypeError, ValueError):
                    pass
            cleaned[gid] = ids
        else:
            try:
                cleaned[gid] = [int(v)]
            except (TypeError, ValueError):
                pass
    return {k: v for k, v in cleaned.items() if v}


def save_soundboard_messages(messages: dict[str, list[int]]) -> None:
    save_json_dict(SOUNDBOARD_MESSAGES_FILE, messages)


def load_soundboard_index_messages() -> dict[str, int]:
    raw = load_json_dict(SOUNDBOARD_INDEX_FILE)
    cleaned: dict[str, int] = {}
    for k, v in raw.items():
        try:
            cleaned[str(k)] = int(v)
        except (TypeError, ValueError):
            continue
    return cleaned


def save_soundboard_index_messages(index_map: dict[str, int]) -> None:
    save_json_dict(SOUNDBOARD_INDEX_FILE, index_map)


def load_soundboard_options() -> dict[str, dict]:
    raw = load_json_dict(SOUNDBOARD_OPTIONS_FILE)
    cleaned: dict[str, dict] = {}
    for k, v in raw.items():
        if isinstance(v, dict):
            cleaned[str(k)] = v
    return cleaned


def save_soundboard_options(opts: dict[str, dict]) -> None:
    save_json_dict(SOUNDBOARD_OPTIONS_FILE, opts)


def get_soundboard_option(guild_id: int, key: str, default):
    gid = str(guild_id)
    bucket = soundboard_options.get(gid, {})
    return bucket.get(key, default)


def set_soundboard_option(guild_id: int, key: str, value):
    gid = str(guild_id)
    bucket = soundboard_options.setdefault(gid, {})
    bucket[key] = value


def load_backup_channels() -> dict[str, int]:
    raw = load_json_dict(BACKUP_CHANNELS_FILE)
    cleaned: dict[str, int] = {}
    for k, v in raw.items():
        try:
            cleaned[str(k)] = int(v)
        except (TypeError, ValueError):
            continue
    return cleaned


def save_backup_channels(channels: dict[str, int]) -> None:
    save_json_dict(BACKUP_CHANNELS_FILE, channels)


def load_volumes() -> dict[str, float]:
    raw = load_json_dict(VOLUME_FILE)
    cleaned: dict[str, float] = {}
    for k, v in raw.items():
        try:
            cleaned[str(k)] = float(v)
        except (TypeError, ValueError):
            continue
    return cleaned


def save_volumes(vols: dict[str, float]) -> None:
    save_json_dict(VOLUME_FILE, vols)


def load_sound_volumes() -> dict[str, float]:
    raw = load_json_dict(SOUND_VOLUMES_FILE)
    cleaned: dict[str, float] = {}
    for k, v in raw.items():
        try:
            cleaned[str(k)] = float(v)
        except (TypeError, ValueError):
            continue
    return cleaned


def save_sound_volumes(vols: dict[str, float]) -> None:
    save_json_dict(SOUND_VOLUMES_FILE, vols)


def load_sound_categories() -> dict[str, str]:
    raw = load_json_dict(SOUND_CATEGORIES_FILE)
    cleaned: dict[str, str] = {}
    for k, v in raw.items():
        if isinstance(k, str) and isinstance(v, str):
            cat = v.strip().lower() or "uncategorized"
            cleaned[k.strip().lower()] = cat
    return cleaned


def save_sound_categories(cats: dict[str, str]) -> None:
    save_json_dict(SOUND_CATEGORIES_FILE, cats)



def load_categories() -> set[str]:
    raw = load_json_any(CATEGORIES_FILE)
    cats: set[str] = set()
    if isinstance(raw, list):
        for v in raw:
            if isinstance(v, str):
                c = v.strip().lower()
                if c:
                    cats.add(c)
    elif isinstance(raw, dict):
        # Backward-compatible: allow {"cats":[...]}
        maybe = raw.get("cats")
        if isinstance(maybe, list):
            for v in maybe:
                if isinstance(v, str):
                    c = v.strip().lower()
                    if c:
                        cats.add(c)
    return cats


def save_categories(cats: set[str]) -> None:
    data = sorted({c.strip().lower() for c in cats if isinstance(c, str) and c.strip()})
    if "uncategorized" not in data:
        data.insert(0, "uncategorized")
    _atomic_write_text(CATEGORIES_FILE, json.dumps(data, indent=2))


def load_sound_stats() -> dict[str, int]:
    raw = load_json_dict(SOUND_STATS_FILE)
    cleaned: dict[str, int] = {}
    for k, v in raw.items():
        try:
            cleaned[str(k)] = int(v)
        except (TypeError, ValueError):
            continue
    return cleaned


def save_sound_stats(stats: dict[str, int]) -> None:
    save_json_dict(SOUND_STATS_FILE, stats)


def load_user_stats() -> dict[str, dict[str, int]]:
    raw = load_json_dict(USER_STATS_FILE)
    cleaned: dict[str, dict[str, int]] = {}
    for user_id, v in raw.items():
        if not isinstance(v, dict):
            continue
        inner: dict[str, int] = {}
        for sound_name, count in v.items():
            try:
                inner[str(sound_name)] = int(count)
            except (TypeError, ValueError):
                continue
        cleaned[str(user_id)] = inner
    return cleaned


def save_user_stats(stats: dict[str, dict[str, int]]) -> None:
    save_json_dict(USER_STATS_FILE, stats)


def load_sounds_meta() -> dict[str, dict]:
    raw = load_json_dict(SOUNDS_META_FILE)
    cleaned: dict[str, dict] = {}
    for k, v in raw.items():
        if isinstance(k, str) and isinstance(v, dict):
            cleaned[k] = v
    return cleaned


def save_sounds_meta(meta: dict[str, dict]) -> None:
    save_json_dict(SOUNDS_META_FILE, meta)


def load_leave_sounds() -> dict[str, str]:
    data = load_json_dict(LEAVE_SOUNDS_FILE)
    return {k: v for k, v in data.items() if isinstance(k, str) and isinstance(v, str)}


def save_leave_sounds(d: dict[str, str]) -> None:
    save_json_dict(LEAVE_SOUNDS_FILE, d)


def load_favorites() -> dict[str, list[str]]:
    raw = load_json_dict(FAVORITES_FILE)
    cleaned: dict[str, list[str]] = {}
    for uid, lst in raw.items():
        if not isinstance(uid, str) or not isinstance(lst, list):
            continue
        cleaned[uid] = [s for s in lst if isinstance(s, str)]
    return cleaned


def save_favorites(d: dict[str, list[str]]) -> None:
    save_json_dict(FAVORITES_FILE, d)


def load_aliases() -> dict[str, str]:
    """alias (lower) -> canonical sound name (lower)."""
    data = load_json_dict(ALIASES_FILE)
    return {
        k.strip().lower(): v.strip().lower()
        for k, v in data.items()
        if isinstance(k, str) and isinstance(v, str) and k.strip() and v.strip()
    }


def save_aliases(d: dict[str, str]) -> None:
    save_json_dict(ALIASES_FILE, d)


def load_sound_cooldowns() -> dict[str, float]:
    raw = load_json_dict(SOUND_COOLDOWNS_FILE)
    out: dict[str, float] = {}
    for k, v in raw.items():
        try:
            out[str(k)] = max(0.0, float(v))
        except (TypeError, ValueError):
            continue
    return out


def save_sound_cooldowns(d: dict[str, float]) -> None:
    save_json_dict(SOUND_COOLDOWNS_FILE, d)


def load_user_play_cooldowns() -> dict[str, float]:
    raw = load_json_dict(USER_PLAY_COOLDOWN_FILE)
    out: dict[str, float] = {}
    for k, v in raw.items():
        try:
            out[str(k)] = max(0.0, float(v))
        except (TypeError, ValueError):
            continue
    return out


def save_user_play_cooldowns(d: dict[str, float]) -> None:
    save_json_dict(USER_PLAY_COOLDOWN_FILE, d)


def load_idle_timeouts() -> dict[str, float]:
    raw = load_json_dict(IDLE_TIMEOUT_FILE)
    out: dict[str, float] = {}
    for k, v in raw.items():
        try:
            out[str(k)] = max(0.0, float(v))
        except (TypeError, ValueError):
            continue
    return out


def save_idle_timeouts(d: dict[str, float]) -> None:
    save_json_dict(IDLE_TIMEOUT_FILE, d)


def load_max_durations() -> dict[str, float]:
    raw = load_json_dict(MAX_DURATION_FILE)
    out: dict[str, float] = {}
    for k, v in raw.items():
        try:
            out[str(k)] = max(0.0, float(v))
        except (TypeError, ValueError):
            continue
    return out


def save_max_durations(d: dict[str, float]) -> None:
    save_json_dict(MAX_DURATION_FILE, d)


def load_entry_leave_cooldowns() -> dict[str, float]:
    raw = load_json_dict(ENTRY_LEAVE_COOLDOWN_FILE)
    out: dict[str, float] = {}
    for k, v in raw.items():
        try:
            out[str(k)] = max(0.0, float(v))
        except (TypeError, ValueError):
            continue
    return out


def save_entry_leave_cooldowns(d: dict[str, float]) -> None:
    save_json_dict(ENTRY_LEAVE_COOLDOWN_FILE, d)


def load_achievements() -> dict[str, list[str]]:
    raw = load_json_dict(ACHIEVEMENTS_FILE)
    out: dict[str, list[str]] = {}
    for uid, lst in raw.items():
        if not isinstance(uid, str) or not isinstance(lst, list):
            continue
        out[uid] = [s for s in lst if isinstance(s, str)]
    return out


def save_achievements(d: dict[str, list[str]]) -> None:
    save_json_dict(ACHIEVEMENTS_FILE, d)


def load_trash_meta() -> dict[str, dict]:
    raw = load_json_dict(TRASH_META_FILE)
    return {k: v for k, v in raw.items() if isinstance(k, str) and isinstance(v, dict)}


def save_trash_meta(d: dict[str, dict]) -> None:
    save_json_dict(TRASH_META_FILE, d)


# =========================
# Globals
# =========================

sounds: dict[str, str] = load_sounds()
entry_sounds: dict[str, str] = load_entry_sounds()
leave_sounds: dict[str, str] = load_leave_sounds()
favorites: dict[str, list[str]] = load_favorites()
aliases: dict[str, str] = load_aliases()
sound_cooldowns: dict[str, float] = load_sound_cooldowns()
user_play_cooldowns: dict[str, float] = load_user_play_cooldowns()
idle_timeouts: dict[str, float] = load_idle_timeouts()
max_durations: dict[str, float] = load_max_durations()  # guild_id -> max sound length (seconds)
entry_leave_cooldowns: dict[str, float] = load_entry_leave_cooldowns()  # guild_id -> replay cooldown (seconds)
achievements_unlocked: dict[str, list[str]] = load_achievements()
trash_meta: dict[str, dict] = load_trash_meta()
TRASH_DIR.mkdir(parents=True, exist_ok=True)

soundboard_channels: dict[str, int] = load_soundboard_channels()
soundboard_messages: dict[str, list[int]] = load_soundboard_messages()
soundboard_index_messages: dict[str, int] = load_soundboard_index_messages()
soundboard_options: dict[str, dict] = load_soundboard_options()

backup_channels: dict[str, int] = load_backup_channels()
volumes: dict[str, float] = load_volumes()  # guild volume
sound_volumes: dict[str, float] = load_sound_volumes()  # per-sound volume
sound_categories: dict[str, str] = load_sound_categories()  # sound -> category
categories_list: set[str] = load_categories()

sound_stats: dict[str, int] = load_sound_stats()
user_sound_stats: dict[str, dict[str, int]] = load_user_stats()
sounds_meta: dict[str, dict] = load_sounds_meta()

# Ensure every sound has a category entry (default: uncategorized)
changed = False
for s in sounds.keys():
    if s not in sound_categories:
        sound_categories[s] = "uncategorized"
        changed = True
# Prune categories for sounds that no longer exist
for s in list(sound_categories.keys()):
    if s not in sounds:
        sound_categories.pop(s, None)
        changed = True
if changed:
    save_sound_categories(sound_categories)

# Maintain category list (allows empty categories created by users)
for c in list(sound_categories.values()):
    if isinstance(c, str) and c.strip():
        categories_list.add(c.strip().lower())
if "uncategorized" not in categories_list:
    categories_list.add("uncategorized")
save_categories(categories_list)

intents = discord.Intents.default()
bot = commands.Bot(command_prefix="!", intents=intents)

synced = False
backup_task_started = False
BOT_START_TIME = time.time()

# Pending /addsound interactions waiting for category selection
pending_addsounds: dict[int, dict] = {}


# =========================
# Voice-event cooldowns
# =========================

# Prevent join/leave spam: per-user per-guild cooldown (seconds).
# Same value applies to entry sounds and leave sounds independently.
# Configurable per guild with /entryleavecooldown; falls back to this default.
DEFAULT_VOICE_EVENT_COOLDOWN_SECONDS = 60 * 60  # 1 hour

# key: "{kind}:{guild_id}:{user_id}" -> last_played_epoch_seconds
_voice_event_last_played: dict[str, float] = {}


def voice_event_cooldown_seconds(guild_id: int) -> float:
    """The configured entry/leave-sound replay cooldown for a guild. 0 = disabled."""
    raw = entry_leave_cooldowns.get(str(guild_id))
    return DEFAULT_VOICE_EVENT_COOLDOWN_SECONDS if raw is None else raw


def voice_event_on_cooldown(kind: str, guild_id: int, user_id: int) -> bool:
    """Returns True if the user's entry/leave sound is still on cooldown.

    `kind` should be either "entry" or "leave" so the two don't interfere.
    Returns True (skip) without recording if on cooldown; records timestamp
    and returns False (allow) otherwise. A cooldown of 0 always allows.
    """
    cooldown = voice_event_cooldown_seconds(guild_id)
    if cooldown <= 0:
        return False

    key = f"{kind}:{guild_id}:{user_id}"
    now = time.time()
    last = float(_voice_event_last_played.get(key, 0.0))
    if now - last < cooldown:
        return True
    _voice_event_last_played[key] = now

    # Light pruning so the dict doesn't grow forever
    if len(_voice_event_last_played) > 5000:
        cutoff = now - (cooldown * 2)
        for k, v in list(_voice_event_last_played.items()):
            if v < cutoff:
                _voice_event_last_played.pop(k, None)

    return False


# Per-sound cooldown (anti-spam for individual sounds). guild-scoped.
# key: "{guild_id}:{sound_name}" -> last_played epoch
_sound_last_played: dict[str, float] = {}

# Per-user global play cooldown. guild-scoped.
# key: "{guild_id}:{user_id}" -> last_played epoch
_user_last_played: dict[str, float] = {}


def sound_cooldown_remaining(guild_id: int, sound_name: str) -> float:
    """Seconds remaining before this sound can be played again. 0.0 = ready."""
    cd = float(sound_cooldowns.get(sound_name, 0.0))
    if cd <= 0:
        return 0.0
    key = f"{guild_id}:{sound_name}"
    last = float(_sound_last_played.get(key, 0.0))
    rem = cd - (time.time() - last)
    return rem if rem > 0 else 0.0


def mark_sound_played(guild_id: int, sound_name: str) -> None:
    _sound_last_played[f"{guild_id}:{sound_name}"] = time.time()


def user_play_cooldown_remaining(guild_id: int, user_id: int) -> float:
    cd = float(user_play_cooldowns.get(str(guild_id), 0.0))
    if cd <= 0:
        return 0.0
    key = f"{guild_id}:{user_id}"
    last = float(_user_last_played.get(key, 0.0))
    rem = cd - (time.time() - last)
    return rem if rem > 0 else 0.0


def mark_user_played(guild_id: int, user_id: int) -> None:
    _user_last_played[f"{guild_id}:{user_id}"] = time.time()


# =========================
# Alias resolution
# =========================

def resolve_sound_name(name: str) -> str | None:
    """Resolve `name` to a canonical sound name, following aliases.

    Returns the canonical name if it (or its alias target) exists in `sounds`,
    otherwise None. Names are normalized to lowercase + stripped first.
    """
    if not isinstance(name, str):
        return None
    n = name.strip().lower()
    if not n:
        return None
    if n in sounds:
        return n
    target = aliases.get(n)
    if target and target in sounds:
        return target
    return None


# =========================
# Audit log + play history (append-only JSONL)
# =========================

_audit_lock = threading.Lock()
_history_lock = threading.Lock()


def _append_jsonl(path: Path, payload: dict, lock: threading.Lock) -> None:
    """Append a JSON line to `path`. Best-effort: failures are logged, not raised."""
    try:
        line = json.dumps(payload, ensure_ascii=False)
    except Exception as e:
        log.warning("Could not serialize audit/history payload: %s", e)
        return
    try:
        with lock:
            path.parent.mkdir(parents=True, exist_ok=True)
            with path.open("a", encoding="utf-8") as f:
                f.write(line + "\n")
    except Exception as e:
        log.warning("Could not append to %s: %s", path, e)


def record_audit(action: str, *, actor_id: str | None = None,
                 actor_name: str | None = None, guild_id: str | None = None,
                 **fields) -> None:
    """Append an action to the audit log."""
    payload = {
        "ts": datetime.now(timezone.utc).isoformat(),
        "action": action,
        "actor_id": str(actor_id) if actor_id else None,
        "actor_name": actor_name,
        "guild_id": str(guild_id) if guild_id else None,
    }
    payload.update({k: v for k, v in fields.items() if v is not None})
    _append_jsonl(AUDIT_FILE, payload, _audit_lock)


PLAY_HISTORY_MAX_BYTES = 10 * 1024 * 1024  # rotate once the log passes ~10 MiB
PLAY_HISTORY_KEEP_LINES = 20_000            # ...and keep only the most recent N events


def _rotate_play_history_if_large() -> None:
    """Trim play_history.jsonl once it grows past PLAY_HISTORY_MAX_BYTES.

    It's append-only and never pruned otherwise, so on a busy, long-lived
    bot it would grow forever. Every reader (`/history`, `/topsoundsperiod`)
    re-parses the whole file, so unbounded growth means unbounded slowdown.
    """
    try:
        if not PLAY_HISTORY_FILE.exists() or PLAY_HISTORY_FILE.stat().st_size <= PLAY_HISTORY_MAX_BYTES:
            return
        with _history_lock:
            if PLAY_HISTORY_FILE.stat().st_size <= PLAY_HISTORY_MAX_BYTES:
                return
            with PLAY_HISTORY_FILE.open("r", encoding="utf-8") as f:
                lines = f.readlines()
            trimmed = lines[-PLAY_HISTORY_KEEP_LINES:]
            _atomic_write_text(PLAY_HISTORY_FILE, "".join(trimmed))
            log.info(
                "Rotated play_history.jsonl: kept last %d of %d lines", len(trimmed), len(lines)
            )
    except Exception as e:
        log.warning("Play history rotation failed: %s", e)


def record_play_event(sound_name: str, *, user_id: str | None = None,
                      guild_id: str | None = None,
                      source: str = "button") -> None:
    """Append a play event to the rolling play-history log."""
    payload = {
        "ts": datetime.now(timezone.utc).isoformat(),
        "sound": sound_name,
        "user_id": str(user_id) if user_id else None,
        "guild_id": str(guild_id) if guild_id else None,
        "source": source,
    }
    _append_jsonl(PLAY_HISTORY_FILE, payload, _history_lock)
    _rotate_play_history_if_large()


def read_play_history(limit: int | None = None) -> list[dict]:
    """Read the play-history log, newest last. Best-effort; tolerates bad lines."""
    if not PLAY_HISTORY_FILE.exists():
        return []
    out: list[dict] = []
    try:
        with PLAY_HISTORY_FILE.open("r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    obj = json.loads(line)
                except Exception:
                    continue
                if isinstance(obj, dict):
                    out.append(obj)
    except Exception as e:
        log.warning("Failed reading play history: %s", e)
        return out
    if limit is not None and limit > 0:
        out = out[-limit:]
    return out


def play_history_in_window(seconds: float) -> list[dict]:
    """Return play events from the last `seconds` seconds."""
    cutoff = time.time() - max(0.0, seconds)
    cutoff_iso = datetime.fromtimestamp(cutoff, tz=timezone.utc).isoformat()
    return [ev for ev in read_play_history() if str(ev.get("ts", "")) >= cutoff_iso]


# =========================
# Achievements (lightweight MVP)
# =========================

ACHIEVEMENTS = {
    "FIRST_ADD":       "Added your first sound",
    "TEN_ADDS":        "Added 10 sounds",
    "FIFTY_ADDS":      "Added 50 sounds",
    "HUNDRED_PLAYS":   "Played 100 sounds",
    "THOUSAND_PLAYS":  "Played 1,000 sounds",
    "VIRAL_SOUND":     "A sound you added has been played 100+ times",
}


def _grant_achievement(user_id: str, code: str) -> bool:
    """Grant an achievement if not already held. Returns True if newly granted."""
    user_id = str(user_id)
    held = achievements_unlocked.setdefault(user_id, [])
    if code in held:
        return False
    held.append(code)
    save_achievements(achievements_unlocked)
    return True


def check_play_achievements(user_id: str | None) -> list[str]:
    """Run after a successful play. Returns newly unlocked codes."""
    if not user_id:
        return []
    granted: list[str] = []
    bucket = user_sound_stats.get(str(user_id), {})
    total_plays = sum(int(v) for v in bucket.values()) if bucket else 0
    if total_plays >= 100 and _grant_achievement(user_id, "HUNDRED_PLAYS"):
        granted.append("HUNDRED_PLAYS")
    if total_plays >= 1000 and _grant_achievement(user_id, "THOUSAND_PLAYS"):
        granted.append("THOUSAND_PLAYS")
    return granted


def check_add_achievements(user_id: str | None) -> list[str]:
    """Run after a successful add. Returns newly unlocked codes."""
    if not user_id:
        return []
    n_added = 0
    for meta in sounds_meta.values():
        if not isinstance(meta, dict):
            continue
        if str(meta.get("added_by_id") or "") == str(user_id):
            n_added += 1
    granted: list[str] = []
    if n_added >= 1 and _grant_achievement(user_id, "FIRST_ADD"):
        granted.append("FIRST_ADD")
    if n_added >= 10 and _grant_achievement(user_id, "TEN_ADDS"):
        granted.append("TEN_ADDS")
    if n_added >= 50 and _grant_achievement(user_id, "FIFTY_ADDS"):
        granted.append("FIFTY_ADDS")
    return granted


def check_viral_achievement_for_sound(sound_name: str) -> str | None:
    """If a sound just hit 100 plays, grant VIRAL_SOUND to its uploader."""
    plays = int(sound_stats.get(sound_name, 0))
    if plays < 100:
        return None
    meta = sounds_meta.get(sound_name) or {}
    uid = str(meta.get("added_by_id") or "")
    if not uid:
        return None
    return uid if _grant_achievement(uid, "VIRAL_SOUND") else None


# =========================
# Idle disconnect (per-guild)
# =========================

# guild_id (str) -> last activity epoch
_voice_last_activity: dict[str, float] = {}


def mark_voice_activity(guild_id: int) -> None:
    _voice_last_activity[str(guild_id)] = time.time()


def voice_idle_seconds(guild_id: int) -> float:
    last = float(_voice_last_activity.get(str(guild_id), 0.0))
    if last <= 0:
        return 0.0
    return max(0.0, time.time() - last)



# =========================
# Analytics helpers
# =========================

def record_sound_added(
    sound_name: str,
    user_id: str | None = None,
    user_name: str | None = None,
    guild_id: str | None = None,
):
    sounds_meta.setdefault(sound_name, {})
    meta = sounds_meta[sound_name]
    if "added_at" not in meta:
        meta["added_at"] = datetime.now(timezone.utc).isoformat()

    # Log who added the sound (going forward)
    if user_id and "added_by_id" not in meta:
        meta["added_by_id"] = str(user_id)
    if user_name and "added_by_name" not in meta:
        meta["added_by_name"] = str(user_name)
    if guild_id and "added_in_guild_id" not in meta:
        meta["added_in_guild_id"] = str(guild_id)

    save_sounds_meta(sounds_meta)


_stats_dirty = False


def record_sound_play(sound_name: str, user_id: str | None = None):
    """Update in-memory play stats. Persisted by `stats_flush_task`, not here.

    This runs on every button press, and writing two JSON files to disk
    (with fsync) synchronously on every play would block the event loop
    for every guild. Debouncing to a periodic flush keeps counts accurate
    in memory immediately while bounding disk I/O.
    """
    global _stats_dirty
    sound_stats[sound_name] = int(sound_stats.get(sound_name, 0)) + 1

    if user_id:
        bucket = user_sound_stats.setdefault(user_id, {})
        bucket[sound_name] = int(bucket.get(sound_name, 0)) + 1

    _stats_dirty = True


def flush_stats_if_dirty() -> bool:
    """Persist sound/user stats if they've changed since the last flush."""
    global _stats_dirty
    if not _stats_dirty:
        return False
    _stats_dirty = False
    save_sound_stats(sound_stats)
    save_user_stats(user_sound_stats)
    return True


# =========================
# Normalize on upload
# =========================

def normalize_with_ffmpeg(input_path: Path, output_path: Path) -> bool:
    """
    Normalizes audio using FFmpeg.
    Writes a WAV with EBU R128-style loudness normalization.
    Returns True on success.
    """
    # We use loudnorm in a single-pass "good enough" mode.
    # Target levels are conservative to avoid clipping.
    cmd = [
        "ffmpeg",
        "-y",
        "-i", str(input_path),
        "-af", "loudnorm=I=-16:TP=-1.5:LRA=11",
        "-ar", "48000",
        "-ac", "2",
        str(output_path)
    ]

    try:
        proc = subprocess.run(
            cmd,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            check=False
        )
        return proc.returncode == 0 and output_path.exists() and output_path.stat().st_size > 0
    except Exception:
        return False


DEFAULT_MAX_SOUND_SECONDS = 30.0


def get_audio_duration_seconds(path: Path) -> float | None:
    """Probe an audio file's length with ffprobe. None if it can't be determined."""
    cmd = [
        "ffprobe", "-v", "error",
        "-show_entries", "format=duration",
        "-of", "default=noprint_wrapped=1:nokey=1",
        str(path),
    ]
    try:
        proc = subprocess.run(
            cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, check=False, text=True
        )
        if proc.returncode != 0:
            return None
        return float(proc.stdout.strip())
    except Exception:
        return None


def max_duration_for_guild(guild_id: int | None) -> float:
    """Seconds a sound may run before /addsound or /replacefile reject it. 0 = unlimited."""
    if guild_id is None:
        return DEFAULT_MAX_SOUND_SECONDS
    raw = max_durations.get(str(guild_id))
    return DEFAULT_MAX_SOUND_SECONDS if raw is None else raw


def sha256_of_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def find_duplicate_sound_by_hash(digest: str, exclude_name: str | None = None) -> str | None:
    """Return the name of an existing sound with the same audio hash, if any."""
    for name, meta in sounds_meta.items():
        if name == exclude_name or not isinstance(meta, dict):
            continue
        if meta.get("sha256") == digest:
            return name
    return None


# =========================
# Audio Mixer (Overlapping)
# =========================

class PCMVolumeSource(discord.AudioSource):
    """
    Apply per-source volume to PCM byte stream (signed int16).

    Uses audioop.mul (C implementation) which clamps to int16 range.
    """
    def __init__(self, source: discord.AudioSource, volume: float):
        super().__init__()
        self.source = source
        self.volume = float(volume)

    def is_opus(self) -> bool:
        return False

    def read(self) -> bytes:
        data = self.source.read()
        if not data:
            return b""
        if self.volume == 1.0:
            return data
        # audioop.mul handles clamping; sample width is 2 bytes (int16).
        return audioop.mul(data, 2, self.volume)

    def cleanup(self):
        try:
            self.source.cleanup()
        except Exception:
            pass


class NamedAudioSource(discord.AudioSource):
    """Tag a source with the sound name so the mixer can stop a single one."""

    def __init__(self, source: discord.AudioSource, name: str):
        super().__init__()
        self.source = source
        self.name = name

    def is_opus(self) -> bool:
        return False

    def read(self) -> bytes:
        return self.source.read()

    def cleanup(self):
        try:
            self.source.cleanup()
        except Exception:
            pass


class AudioMixer(discord.AudioSource):
    """
    Mixes multiple PCM sources together (16-bit signed stereo).
    Applies server-wide volume to final mix.
    """

    def __init__(self):
        super().__init__()
        self.sources: list[discord.AudioSource] = []
        self.lock = threading.Lock()
        self.volume: float = 1.0  # guild volume

    def is_opus(self) -> bool:
        return False

    def add_source(self, source: discord.AudioSource):
        with self.lock:
            self.sources.append(source)

    def add_named_source(self, source: discord.AudioSource, name: str):
        self.add_source(NamedAudioSource(source, name))

    def stop_by_name(self, name: str) -> int:
        """Remove and clean up any sources matching `name`. Returns # stopped."""
        n = name.strip().lower()
        with self.lock:
            keep: list[discord.AudioSource] = []
            removed: list[discord.AudioSource] = []
            for s in self.sources:
                if isinstance(s, NamedAudioSource) and s.name == n:
                    removed.append(s)
                else:
                    keep.append(s)
            self.sources = keep
        for s in removed:
            try:
                s.cleanup()
            except Exception:
                pass
        return len(removed)

    def active_names(self) -> list[str]:
        with self.lock:
            return [s.name for s in self.sources if isinstance(s, NamedAudioSource)]

    def read(self) -> bytes:
        # Snapshot the source list under the lock, then release before reading.
        # This avoids serializing audio reads (which can stall on FFmpeg pipes)
        # against add_source() callers from other threads.
        with self.lock:
            srcs = list(self.sources)

        if not srcs:
            return b""

        buffers: list[bytes] = []
        dead: list[discord.AudioSource] = []

        for src in srcs:
            try:
                data = src.read()
            except Exception:
                data = b""

            if not data:
                dead.append(src)
            else:
                buffers.append(data)

        if dead:
            with self.lock:
                for src in dead:
                    try:
                        self.sources.remove(src)
                    except ValueError:
                        pass
            for src in dead:
                try:
                    src.cleanup()
                except Exception:
                    pass

        if not buffers:
            return b""

        max_len = max(len(b) for b in buffers)

        # Pre-attenuate each buffer by 1/N so the sum can't clip,
        # matching the original behavior of averaging.
        count = len(buffers)
        if count == 1:
            mixed = buffers[0]
            if len(mixed) < max_len:
                mixed = mixed + b"\x00" * (max_len - len(mixed))
        else:
            inv_count = 1.0 / count
            scaled: list[bytes] = []
            for b in buffers:
                if len(b) < max_len:
                    b = b + b"\x00" * (max_len - len(b))
                scaled.append(audioop.mul(b, 2, inv_count))
            mixed = scaled[0]
            for b in scaled[1:]:
                mixed = audioop.add(mixed, b, 2)

        # Apply guild-wide volume (clamped by audioop.mul).
        if self.volume != 1.0:
            mixed = audioop.mul(mixed, 2, self.volume)

        return mixed

    def cleanup(self):
        with self.lock:
            for src in self.sources:
                try:
                    src.cleanup()
                except Exception:
                    pass
            self.sources.clear()


async def ensure_voice_channel(
    guild: discord.Guild,
    channel: discord.VoiceChannel,
) -> discord.VoiceClient | None:
    voice_client: discord.VoiceClient | None = guild.voice_client
    try:
        if voice_client and voice_client.channel != channel:
            await voice_client.move_to(channel)
        elif not voice_client:
            voice_client = await channel.connect()
    except Exception as e:
        log.warning("Failed to connect/move to channel %s: %s", channel, e)
        return None
    return voice_client


def get_or_create_mixer(voice_client: discord.VoiceClient) -> AudioMixer:
    mixer = getattr(voice_client, "mixer", None)
    if not isinstance(mixer, AudioMixer):
        mixer = AudioMixer()
        setattr(voice_client, "mixer", mixer)

    guild = getattr(voice_client, "guild", None)
    if guild:
        mixer.volume = float(volumes.get(str(guild.id), 1.0))

    return mixer


class PlayResult:
    OK = "ok"
    UNKNOWN = "unknown_sound"
    MISSING = "missing_file"
    NO_VOICE = "no_voice"
    SOUND_COOLDOWN = "sound_cooldown"
    USER_COOLDOWN = "user_cooldown"


async def play_overlapping_sound(
    guild: discord.Guild,
    channel: discord.VoiceChannel,
    sound_name: str,
    user: discord.Member | None = None,
    *,
    source: str = "button",
    bypass_cooldowns: bool = False,
) -> str:
    """Play a sound, mixing into any current playback.

    Returns a PlayResult code so callers can present specific messages
    (e.g. "still on cooldown").
    """
    canonical = resolve_sound_name(sound_name)
    if not canonical:
        return PlayResult.UNKNOWN

    # Cooldowns (skipped for entry/leave-sound playback so user-set sounds
    # always fire when allowed by the voice-event cooldown).
    if not bypass_cooldowns and source == "button":
        rem_sound = sound_cooldown_remaining(guild.id, canonical)
        if rem_sound > 0:
            return PlayResult.SOUND_COOLDOWN
        if user is not None:
            rem_user = user_play_cooldown_remaining(guild.id, user.id)
            if rem_user > 0:
                return PlayResult.USER_COOLDOWN

    filename = sounds.get(canonical)
    if not filename:
        return PlayResult.UNKNOWN

    sound_path = SOUNDS_DIR / filename
    if not sound_path.exists():
        return PlayResult.MISSING

    voice_client = await ensure_voice_channel(guild, channel)
    if not voice_client:
        return PlayResult.NO_VOICE

    mixer = get_or_create_mixer(voice_client)

    base_source = discord.FFmpegPCMAudio(str(sound_path))

    # Per-sound volume wrapper.
    per_vol = float(sound_volumes.get(canonical, 1.0))
    if per_vol != 1.0:
        wrapped: discord.AudioSource = PCMVolumeSource(base_source, per_vol)
    else:
        wrapped = base_source

    # Tag with the sound name so /stopone can target it.
    mixer.add_named_source(wrapped, canonical)

    if not voice_client.is_playing():
        def after_playback(error: Exception | None):
            if error:
                log.warning("AudioMixer playback finished with error: %s", error)

        voice_client.play(mixer, after=after_playback)

    # Mark activity for cooldowns and idle-disconnect.
    mark_voice_activity(guild.id)
    if source == "button":
        mark_sound_played(guild.id, canonical)
        if user is not None:
            mark_user_played(guild.id, user.id)

    # Stats + history.
    user_id_str = str(user.id) if user else None
    try:
        record_sound_play(canonical, user_id_str)
    except Exception as e:
        log.warning("Stats record error: %s", e)

    try:
        record_play_event(
            canonical, user_id=user_id_str, guild_id=str(guild.id), source=source
        )
    except Exception as e:
        log.warning("Play history record error: %s", e)

    # Achievements (best-effort, don't block playback on failures).
    try:
        check_play_achievements(user_id_str)
        check_viral_achievement_for_sound(canonical)
    except Exception as e:
        log.debug("Achievement check error: %s", e)

    return PlayResult.OK


# =========================
# Autocomplete
# =========================

async def sound_name_autocomplete(
    interaction: discord.Interaction,
    current: str,
) -> list[app_commands.Choice[str]]:
    current = (current or "").lower()
    names = sorted(sounds.keys())
    if current:
        names = [n for n in names if current in n.lower()]
    return [app_commands.Choice(name=n, value=n) for n in names[:25]]


async def category_autocomplete(
    interaction: discord.Interaction,
    current: str,
) -> list[app_commands.Choice[str]]:
    current = (current or "").strip().lower()
    cats = set()
    try:
        cats |= {c for c in categories_list if isinstance(c, str)}
    except Exception:
        pass
    cats |= {c for c in sound_categories.values() if isinstance(c, str) and c}
    cats = {c.strip().lower() for c in cats if isinstance(c, str) and c.strip()}
    if "uncategorized" not in cats:
        cats.add("uncategorized")

    sorted_cats = sorted(cats)
    if current:
        sorted_cats = [c for c in sorted_cats if current in c]
    return [app_commands.Choice(name=c, value=c) for c in sorted_cats[:25]]


# =========================
# UI: Buttons & Views
# =========================

class SoundButton(discord.ui.Button):
    def __init__(self, label: str, sound_name: str):
        super().__init__(label=label, style=discord.ButtonStyle.primary)
        self.sound_name = sound_name

    async def callback(self, interaction: discord.Interaction):
        user = interaction.user
        if not isinstance(user, discord.Member):
            if not interaction.response.is_done():
                await interaction.response.send_message(
                    "Couldn't determine your voice channel.",
                    ephemeral=True
                )
            return

        if not user.voice or not user.voice.channel:
            if not interaction.response.is_done():
                await interaction.response.send_message(
                    "Join a voice channel first.",
                    ephemeral=True
                )
            return

        guild = interaction.guild
        if guild is None:
            if not interaction.response.is_done():
                await interaction.response.send_message(
                    "This only works in servers.",
                    ephemeral=True
                )
            return

        voice_channel = user.voice.channel
        result = await play_overlapping_sound(guild, voice_channel, self.sound_name, user=user)

        if interaction.response.is_done():
            return

        if result == PlayResult.OK:
            await interaction.response.defer(ephemeral=True)
        elif result == PlayResult.SOUND_COOLDOWN:
            rem = sound_cooldown_remaining(guild.id, self.sound_name)
            await interaction.response.send_message(
                f"`{self.sound_name}` is on cooldown — try again in **{rem:.1f}s**.",
                ephemeral=True,
            )
        elif result == PlayResult.USER_COOLDOWN:
            rem = user_play_cooldown_remaining(guild.id, user.id)
            await interaction.response.send_message(
                f"You're playing sounds too fast — try again in **{rem:.1f}s**.",
                ephemeral=True,
            )
        elif result == PlayResult.UNKNOWN:
            await interaction.response.send_message(
                f"`{self.sound_name}` is no longer in the library.", ephemeral=True
            )
        elif result == PlayResult.MISSING:
            await interaction.response.send_message(
                f"Sound file for `{self.sound_name}` is missing on disk.", ephemeral=True
            )
        else:
            await interaction.response.send_message(
                f"Failed to play sound `{self.sound_name}`.", ephemeral=True
            )


class SoundboardView(discord.ui.View):
    def __init__(
        self,
        sound_names: list[str],
        page: int = 0,
        timeout: float | None = None,
        show_nav: bool = True,
    ):
        super().__init__(timeout=timeout)
        self.sound_names = sound_names
        self.page = page
        self.page_count = max(1, math.ceil(len(sound_names) / PAGE_SIZE))
        self.show_nav = show_nav

        start = page * PAGE_SIZE
        end = start + PAGE_SIZE
        for name in sound_names[start:end]:
            self.add_item(SoundButton(label=name, sound_name=name))

        if self.page_count > 1 and self.show_nav:
            self.add_item(SoundboardPrevButton())
            self.add_item(SoundboardNextButton())


class SoundboardPrevButton(discord.ui.Button):
    def __init__(self):
        super().__init__(label="◀ Prev", style=discord.ButtonStyle.secondary, row=4)

    async def callback(self, interaction: discord.Interaction):
        view: SoundboardView = self.view  # type: ignore
        new_page = (view.page - 1) % view.page_count
        new_view = SoundboardView(view.sound_names, page=new_page, show_nav=True, timeout=None)
        await interaction.response.edit_message(
            content=f"Soundboard (page {new_page + 1}/{view.page_count}):",
            view=new_view
        )


class SoundboardNextButton(discord.ui.Button):
    def __init__(self):
        super().__init__(label="Next ▶", style=discord.ButtonStyle.secondary, row=4)

    async def callback(self, interaction: discord.Interaction):
        view: SoundboardView = self.view  # type: ignore
        new_page = (view.page + 1) % view.page_count
        new_view = SoundboardView(view.sound_names, page=new_page, show_nav=True, timeout=None)
        await interaction.response.edit_message(
            content=f"Soundboard (page {new_page + 1}/{view.page_count}):",
            view=new_view
        )



class CategorySelect(discord.ui.Select):
    def __init__(self, categories: list[str], current_category: str):
        options = [discord.SelectOption(label="all", value="all", default=(current_category == "all"))]
        for c in categories[:24]:
            options.append(discord.SelectOption(label=c, value=c, default=(current_category == c)))
        super().__init__(placeholder="Choose a category…", min_values=1, max_values=1, options=options, row=0)

    async def callback(self, interaction: discord.Interaction):
        view: CategorySoundboardView = self.view  # type: ignore
        new_cat = self.values[0]
        new_view = CategorySoundboardView(category=new_cat, page=0, timeout=None)
        await interaction.response.edit_message(content=new_view.header_text(), view=new_view)


class CategoryPrevButton(discord.ui.Button):
    def __init__(self):
        super().__init__(label="◀ Prev", style=discord.ButtonStyle.secondary, row=4)

    async def callback(self, interaction: discord.Interaction):
        view: CategorySoundboardView = self.view  # type: ignore
        new_page = (view.page - 1) % view.page_count
        new_view = CategorySoundboardView(category=view.category, page=new_page, timeout=None)
        await interaction.response.edit_message(content=new_view.header_text(), view=new_view)


class CategoryNextButton(discord.ui.Button):
    def __init__(self):
        super().__init__(label="Next ▶", style=discord.ButtonStyle.secondary, row=4)

    async def callback(self, interaction: discord.Interaction):
        view: CategorySoundboardView = self.view  # type: ignore
        new_page = (view.page + 1) % view.page_count
        new_view = CategorySoundboardView(category=view.category, page=new_page, timeout=None)
        await interaction.response.edit_message(content=new_view.header_text(), view=new_view)



# =========================
# UI: /addsound category prompt
# =========================

class AddSoundCategorySelect(discord.ui.Select):
    def __init__(self, categories: list[str], owner_id: int):
        options = []
        cats = [c for c in categories if c != "uncategorized"]
        if "uncategorized" in categories:
            options.append(discord.SelectOption(label="uncategorized", value="uncategorized"))
        for c in cats[:23]:
            options.append(discord.SelectOption(label=c, value=c))
        options.append(discord.SelectOption(label="➕ Create new category…", value="__create__"))
        super().__init__(placeholder="Pick a category for this sound…", min_values=1, max_values=1, options=options)
        self.owner_id = owner_id

    async def callback(self, interaction: discord.Interaction):
        if interaction.user.id != self.owner_id:
            await interaction.response.send_message("Only the person adding the sound can choose its category.", ephemeral=True)
            return

        selected = self.values[0]
        view: AddSoundCategoryView = self.view  # type: ignore

        if selected == "__create__":
            await interaction.response.send_modal(CreateCategoryForAddSoundModal(owner_id=self.owner_id, token=view.token))
            return

        await finalize_pending_addsound(interaction, token=view.token, category=selected)


class AddSoundCategoryView(discord.ui.View):
    def __init__(self, token: int, owner_id: int, categories: list[str]):
        super().__init__(timeout=120)
        self.token = token
        self.owner_id = owner_id
        self.add_item(AddSoundCategorySelect(categories=categories, owner_id=owner_id))

    async def on_timeout(self):
        pending = pending_addsounds.pop(self.token, None)
        if isinstance(pending, dict):
            tmp_path = pending.get("tmp_path")
            try:
                if tmp_path:
                    Path(tmp_path).unlink(missing_ok=True)  # type: ignore[arg-type]
            except Exception:
                pass


class CreateCategoryForAddSoundModal(discord.ui.Modal, title="Create a category"):
    category_name = discord.ui.TextInput(
        label="Category name",
        placeholder="e.g. memes, sfx, music",
        required=True,
        max_length=32,
    )

    def __init__(self, owner_id: int, token: int):
        super().__init__()
        self.owner_id = owner_id
        self.token = token

    async def on_submit(self, interaction: discord.Interaction):
        if interaction.user.id != self.owner_id:
            await interaction.response.send_message("Only the person adding the sound can create a category here.", ephemeral=True)
            return

        cat = (str(self.category_name.value) or "").strip().lower()
        if not cat:
            await interaction.response.send_message("Please enter a valid category name.", ephemeral=True)
            return

        categories_list.add(cat)
        save_categories(categories_list)
        await finalize_pending_addsound(interaction, token=self.token, category=cat)


async def finalize_pending_addsound(interaction: discord.Interaction, token: int, category: str):
    pending = pending_addsounds.pop(token, None)
    if not isinstance(pending, dict):
        await interaction.response.send_message("That add request has expired. Please run `/addsound` again.", ephemeral=True)
        return

    safe_name = pending["sound_name"]
    tmp_path = Path(pending["tmp_path"])
    final_filename = pending["final_filename"]

    try:
        final_path = SOUNDS_DIR / final_filename
        final_path.write_bytes(tmp_path.read_bytes())
    except Exception as e:
        try:
            tmp_path.unlink(missing_ok=True)
        except Exception:
            pass
        await interaction.response.send_message(f"Failed to save the sound file: {e}", ephemeral=True)
        return

    try:
        tmp_path.unlink(missing_ok=True)
    except Exception:
        pass

    sounds[safe_name] = final_filename
    save_sounds(sounds)

    cat = (category or "").strip().lower() or "uncategorized"
    sound_categories[safe_name] = cat
    save_sound_categories(sound_categories)
    categories_list.add(cat)
    save_categories(categories_list)

    user_name = getattr(interaction.user, "display_name", None) or getattr(interaction.user, "name", None) or str(interaction.user)
    gid = str(interaction.guild.id) if interaction.guild else None
    record_sound_added(safe_name, user_id=str(interaction.user.id), user_name=str(user_name), guild_id=gid)

    file_hash = pending.get("sha256")
    duplicate_of = None
    if isinstance(file_hash, str) and file_hash:
        duplicate_of = find_duplicate_sound_by_hash(file_hash, exclude_name=safe_name)
        sounds_meta.setdefault(safe_name, {})["sha256"] = file_hash
        save_sounds_meta(sounds_meta)

    sound_volumes.setdefault(safe_name, 1.0)
    save_sound_volumes(sound_volumes)

    record_audit(
        "add_sound",
        actor_id=str(interaction.user.id),
        actor_name=str(user_name),
        guild_id=gid,
        sound=safe_name,
        category=cat,
    )

    granted = check_add_achievements(str(interaction.user.id))
    msg = f"✅ Added new sound: **{safe_name}** in category `{cat}`."
    if duplicate_of:
        msg += f"\n⚠️ Heads up: this sounds identical to `{duplicate_of}`, already in the library."
    if granted:
        nice = ", ".join(ACHIEVEMENTS.get(c, c) for c in granted)
        msg += f"\n🏅 Unlocked: *{nice}*"

    await interaction.response.send_message(msg, ephemeral=True)

    await refresh_everything_after_library_change()


class CategorySoundboardView(discord.ui.View):
    def __init__(self, category: str = "all", page: int = 0, timeout: float | None = None):
        super().__init__(timeout=timeout)
        self.category = (category or "all").strip().lower() or "all"
        self.page = page

        cat_map: dict[str, list[str]] = {}
        for s in sounds.keys():
            c = sound_categories.get(s, "uncategorized") or "uncategorized"
            cat_map.setdefault(c, []).append(s)

        for c in list(cat_map.keys()):
            cat_map[c] = sorted(cat_map[c])

        all_sounds = sorted(sounds.keys())
        # Build category list: include empty categories created by users too
        all_known_cats = set(categories_list) | set(cat_map.keys())
        if "uncategorized" not in all_known_cats:
            all_known_cats.add("uncategorized")
        categories = sorted(
            all_known_cats,
            key=lambda c: (-len(cat_map.get(c, [])), c)
        )

        if self.category == "all":
            self.sound_names = all_sounds
        else:
            self.sound_names = cat_map.get(self.category, [])

        self.page_count = max(1, math.ceil(len(self.sound_names) / PAGE_SIZE))

        self.add_item(CategorySelect(categories=categories, current_category=self.category))

        start = page * PAGE_SIZE
        end = start + PAGE_SIZE
        for name in self.sound_names[start:end]:
            self.add_item(SoundButton(label=name, sound_name=name))

        if self.page_count > 1:
            self.add_item(CategoryPrevButton())
            self.add_item(CategoryNextButton())

    def header_text(self) -> str:
        return f"Soundboard — category: **{self.category}** (page {self.page + 1}/{self.page_count}):"

class CategoryJumpSelect(discord.ui.Select):
    def __init__(self, guild_id: int, channel_id: int, items: list[tuple[str, int]], placeholder: str):
        self.guild_id = guild_id
        self.channel_id = channel_id
        options = []
        for cat, mid in items:
            label = cat[:100]
            options.append(discord.SelectOption(label=label, value=str(mid)))
        super().__init__(placeholder=placeholder, min_values=1, max_values=1, options=options)

    async def callback(self, interaction: discord.Interaction):
        mid = self.values[0]
        url = f"https://discord.com/channels/{self.guild_id}/{self.channel_id}/{mid}"
        await interaction.response.send_message(f"Jump: {url}", ephemeral=True)


class SoundboardIndexView(discord.ui.View):
    """Index for the persistent soundboard.

    If there are <=25 categories, we render URL buttons for quick jumping.
    If there are more, we render one or more selects (25 options each) and
    reply with an ephemeral link when the user picks one.
    """
    def __init__(self, guild_id: int, channel_id: int, category_first_message_ids: dict[str, int]):
        super().__init__(timeout=None)

        # Sort categories; put uncategorized last
        items = sorted(
            category_first_message_ids.items(),
            key=lambda kv: (kv[0] == "uncategorized", kv[0])
        )

        if len(items) <= 25:
            for cat, mid in items:
                url = f"https://discord.com/channels/{guild_id}/{channel_id}/{mid}"
                self.add_item(discord.ui.Button(
                    label=cat[:80],
                    style=discord.ButtonStyle.link,
                    url=url
                ))
        else:
            # Chunk into groups of 25 select options
            for i in range(0, len(items), 25):
                chunk = items[i:i+25]
                placeholder = f"Jump to category ({i+1}-{i+len(chunk)})"
                self.add_item(CategoryJumpSelect(guild_id, channel_id, chunk, placeholder=placeholder))


# =========================
# Persistent Soundboard improvements
# =========================

async def delete_tracked_persistent_messages(
    guild: discord.Guild,
    channel: discord.TextChannel,
):
    gid = str(guild.id)

    old_ids = soundboard_messages.get(gid, [])
    for mid in old_ids:
        try:
            msg = await channel.fetch_message(mid)
            await msg.delete()
        except Exception:
            pass

    idx_id = soundboard_index_messages.get(gid)
    if idx_id:
        try:
            msg = await channel.fetch_message(idx_id)
            await msg.delete()
        except Exception:
            pass


async def send_persistent_soundboard_for_guild(guild: discord.Guild):
    gid = str(guild.id)
    channel_id = soundboard_channels.get(gid)
    if not channel_id:
        return

    channel = guild.get_channel(channel_id)
    if not isinstance(channel, discord.TextChannel):
        return

    await delete_tracked_persistent_messages(guild, channel)

    if not sounds:
        soundboard_messages.pop(gid, None)
        soundboard_index_messages.pop(gid, None)
        save_soundboard_messages(soundboard_messages)
        save_soundboard_index_messages(soundboard_index_messages)
        return

    pin_enabled = bool(get_soundboard_option(guild.id, "pin", False))
    index_enabled = bool(get_soundboard_option(guild.id, "index", True))

    # Build category -> [sounds]
    cat_to_sounds: dict[str, list[str]] = {}
    for s in sounds.keys():
        cat = (sound_categories.get(s, "uncategorized") or "uncategorized").strip().lower()
        if not cat:
            cat = "uncategorized"
        cat_to_sounds.setdefault(cat, []).append(s)

    # Sort sounds within each category
    for cat, items in cat_to_sounds.items():
        items.sort()

    # Sort categories; put uncategorized last
    categories = sorted(cat_to_sounds.keys(), key=lambda c: (c == "uncategorized", c))

    # If index is enabled, create it first so it sits at the top of the channel
    idx_msg: Optional[discord.Message] = None
    if index_enabled:
        idx_msg = await channel.send("📌 **Soundboard Index** (building…)")
        soundboard_index_messages[gid] = idx_msg.id
        save_soundboard_index_messages(soundboard_index_messages)

        if pin_enabled:
            try:
                await idx_msg.pin(reason="Persistent soundboard index")
            except Exception:
                pass

    new_page_ids: list[int] = []
    category_first_message_ids: dict[str, int] = {}

    # Send one or more messages per category (paged if needed)
    for cat in categories:
        names = cat_to_sounds.get(cat, [])
        if not names:
            continue

        page_count = max(1, math.ceil(len(names) / PAGE_SIZE))

        for page in range(page_count):
            view = SoundboardView(names, page=page, show_nav=False, timeout=None)
            if page_count == 1:
                header = f"📂 **{cat}**"
            else:
                header = f"📂 **{cat}** (page {page + 1}/{page_count})"
            msg = await channel.send(header, view=view)

            if cat not in category_first_message_ids:
                category_first_message_ids[cat] = msg.id

            new_page_ids.append(msg.id)

            if pin_enabled:
                try:
                    await msg.pin(reason="Persistent soundboard category page")
                except Exception:
                    pass

    soundboard_messages[gid] = new_page_ids
    save_soundboard_messages(soundboard_messages)

    # Finalize / update index message (now that we have category message ids)
    if index_enabled and idx_msg is not None:
        index_view = SoundboardIndexView(guild.id, channel.id, category_first_message_ids)
        try:
            await idx_msg.edit(content="📌 **Soundboard Index**", view=index_view)
        except Exception:
            pass
    else:
        soundboard_index_messages.pop(gid, None)
        save_soundboard_index_messages(soundboard_index_messages)


async def refresh_all_persistent_soundboards():
    for g in bot.guilds:
        if str(g.id) in soundboard_channels:
            try:
                await send_persistent_soundboard_for_guild(g)
            except Exception as e:
                log.warning("Persistent refresh failed for guild %s: %s", g.id, e)


# =========================
# AFK move helper
# =========================

async def move_bot_to_afk_if_alone(guild: discord.Guild):
    voice_client = guild.voice_client
    if not voice_client or not voice_client.channel:
        return

    current = voice_client.channel
    if not isinstance(current, discord.VoiceChannel):
        return

    non_bot_members = [m for m in current.members if not m.bot]
    if non_bot_members:
        return

    afk = guild.afk_channel
    if not afk or not isinstance(afk, discord.VoiceChannel):
        return

    if current.id == afk.id:
        return

    try:
        await voice_client.move_to(afk)
    except Exception as e:
        log.warning("Failed to move to AFK in guild %s: %s", guild.id, e)


# =========================
# Voice state event
# =========================

@bot.event
async def on_voice_state_update(
    member: discord.Member,
    before: discord.VoiceState,
    after: discord.VoiceState,
):
    # Entry sound: user joined a (different) channel.
    if before.channel != after.channel and after.channel is not None:
        sound_name = entry_sounds.get(str(member.id))
        if sound_name and sound_name in sounds and isinstance(after.channel, discord.VoiceChannel):
            if not voice_event_on_cooldown("entry", member.guild.id, member.id):
                try:
                    await play_overlapping_sound(
                        member.guild, after.channel, sound_name, user=member, source="entry"
                    )
                except Exception as e:
                    log.warning("Entry sound error for user %s: %s", member.id, e)

    # Leave sound: user left a (different) channel. Only play if the bot is
    # already in that channel — drive-by joins would be more disruptive than
    # the sound is worth.
    if (
        before.channel is not None
        and before.channel != after.channel
        and isinstance(before.channel, discord.VoiceChannel)
    ):
        leave_name = leave_sounds.get(str(member.id))
        if leave_name and leave_name in sounds:
            vc = member.guild.voice_client
            if (
                vc
                and getattr(vc, "channel", None)
                and vc.channel.id == before.channel.id
                and not voice_event_on_cooldown("leave", member.guild.id, member.id)
            ):
                try:
                    await play_overlapping_sound(
                        member.guild, before.channel, leave_name, user=member, source="leave"
                    )
                except Exception as e:
                    log.warning("Leave sound error for user %s: %s", member.id, e)

    try:
        await move_bot_to_afk_if_alone(member.guild)
    except Exception as e:
        log.warning("AFK check error in guild %s: %s", member.guild.id, e)


# =========================
# Backup system (Daily)
# =========================

BACKUP_EXCLUDE_NAMES = {
    "sounds",  # do not back up audio files (too large for Discord)

    ".env",
    ".git",
    ".venv",
    "venv",
    "__pycache__",
    ".pytest_cache",
    ".mypy_cache",
    ".idea",
    ".vscode",
}

BACKUP_EXCLUDE_EXTS = {".pyc", ".pyo", ".log"}


def should_exclude_path(path: Path) -> bool:
    # Exclude common junk + the sounds directory (audio backups can exceed Discord limits)
    if path == SOUNDS_DIR or SOUNDS_DIR in path.parents:
        return True
    if any(part in BACKUP_EXCLUDE_NAMES for part in path.parts):
        return True
    if path.name in BACKUP_EXCLUDE_NAMES:
        return True
    if path.suffix.lower() in BACKUP_EXCLUDE_EXTS:
        return True
    return False


def build_backup_zip_bytes(base_dir: Path) -> io.BytesIO:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for p in base_dir.rglob("*"):
            if p.is_dir():
                continue
            if should_exclude_path(p):
                continue
            if p.name.startswith("backup_") and p.suffix.lower() == ".zip":
                continue

            try:
                arcname = p.relative_to(base_dir).as_posix()
            except ValueError:
                arcname = p.name

            zf.write(p, arcname)

    buf.seek(0)
    return buf


def _guild_upload_limit_bytes(guild: discord.Guild | None) -> int:
    """Best-effort upload size cap for the guild (falls back to 10 MiB)."""
    if guild is not None:
        try:
            limit = int(getattr(guild, "filesize_limit", 0) or 0)
            if limit > 0:
                return limit
        except Exception:
            pass
    return 10 * 1024 * 1024


async def upload_backup_to_channel(channel: discord.TextChannel):
    base_dir = Path(".").resolve()
    # Build the zip in a worker thread so we don't block the event loop.
    buf = await asyncio.to_thread(build_backup_zip_bytes, base_dir)

    timestamp = datetime.now(timezone.utc).strftime("%Y-%m-%d_%H-%M-%S_UTC")
    filename = f"backup_{timestamp}.zip"

    size = buf.getbuffer().nbytes
    limit = _guild_upload_limit_bytes(channel.guild)
    if size > limit:
        await channel.send(
            f"⚠️ Backup is **{size / (1024*1024):.1f} MiB**, which exceeds this server's "
            f"upload limit (~{limit / (1024*1024):.1f} MiB). Backup not uploaded."
        )
        return

    discord_file = discord.File(fp=buf, filename=filename)
    await channel.send(content=f"🗄️ Backup created: **{timestamp}**", file=discord_file)


@tasks.loop(hours=24)
async def daily_backup_task():
    for guild in bot.guilds:
        cid = backup_channels.get(str(guild.id))
        if not cid:
            continue

        channel = guild.get_channel(cid)
        if not isinstance(channel, discord.TextChannel):
            continue

        try:
            await upload_backup_to_channel(channel)
        except Exception as e:
            log.exception("Daily backup failed for guild %s: %s", guild.id, e)


@daily_backup_task.before_loop
async def before_daily_backup():
    await bot.wait_until_ready()


# =========================
# Export/Import sounds
# =========================

def build_sounds_export_zip() -> io.BytesIO:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        if CONFIG_FILE.exists():
            zf.write(CONFIG_FILE, CONFIG_FILE.name)

        if SOUNDS_META_FILE.exists():
            zf.write(SOUNDS_META_FILE, SOUNDS_META_FILE.name)

        if SOUND_VOLUMES_FILE.exists():
            zf.write(SOUND_VOLUMES_FILE, SOUND_VOLUMES_FILE.name)

        if SOUND_CATEGORIES_FILE.exists():
            zf.write(SOUND_CATEGORIES_FILE, SOUND_CATEGORIES_FILE.name)

        if SOUNDS_DIR.exists():
            for p in SOUNDS_DIR.rglob("*"):
                if p.is_dir():
                    continue
                arcname = f"{SOUNDS_DIR.name}/{p.name}"
                zf.write(p, arcname)

    buf.seek(0)
    return buf


def safe_extract_zip_member(zf: zipfile.ZipFile, member: zipfile.ZipInfo, dest: Path) -> Path | None:
    """Safely extract a single zip member into `dest`.

    Rejects absolute paths, ".." segments, and any resolved target that
    escapes `dest`. Streams the data instead of buffering the full member
    in memory.
    """
    raw = member.filename.replace("\\", "/")
    parts = [p for p in raw.split("/") if p not in ("", ".")]
    if not parts:
        return None
    if any(p == ".." for p in parts):
        return None
    # Reject absolute paths (POSIX "/foo", Windows "C:\foo", UNC "\\server").
    candidate = Path(*parts)
    if candidate.is_absolute() or Path(raw).is_absolute():
        return None

    dest_resolved = dest.resolve()
    target = (dest_resolved / candidate).resolve()
    try:
        target.relative_to(dest_resolved)
    except ValueError:
        return None

    target.parent.mkdir(parents=True, exist_ok=True)
    with zf.open(member) as src, target.open("wb") as out:
        shutil.copyfileobj(src, out)

    return target


async def import_sounds_from_zip_bytes(data: bytes) -> tuple[int, int, int]:
    added = 0
    skipped = 0
    files_copied = 0

    with tempfile.TemporaryDirectory() as tmpdir:
        tmp = Path(tmpdir)
        zip_path = tmp / "import.zip"
        zip_path.write_bytes(data)

        with zipfile.ZipFile(zip_path, "r") as zf:
            for member in zf.infolist():
                if member.is_dir():
                    continue
                safe_extract_zip_member(zf, member, tmp)

        imported_map: dict[str, str] = {}
        imported_meta: dict[str, dict] = {}
        imported_vols: dict[str, float] = {}

        imp_sounds_json = tmp / "sounds.json"
        if imp_sounds_json.exists():
            try:
                raw = json.loads(imp_sounds_json.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    for k, v in raw.items():
                        if isinstance(k, str) and isinstance(v, str):
                            imported_map[k.lower()] = v
            except Exception:
                imported_map = {}

        imp_meta_json = tmp / "sounds_meta.json"
        if imp_meta_json.exists():
            try:
                raw = json.loads(imp_meta_json.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    for k, v in raw.items():
                        if isinstance(k, str) and isinstance(v, dict):
                            imported_meta[k.lower()] = v
            except Exception:
                imported_meta = {}

        imp_vol_json = tmp / "sound_volumes.json"
        if imp_vol_json.exists():
            try:
                raw = json.loads(imp_vol_json.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    for k, v in raw.items():
                        try:
                            imported_vols[str(k).lower()] = float(v)
                        except Exception:
                            pass
            except Exception:
                imported_vols = {}

        imported_cats: dict[str, str] = {}

        imp_cats_json = tmp / "sound_categories.json"
        if imp_cats_json.exists():
            try:
                raw = json.loads(imp_cats_json.read_text(encoding="utf-8"))
                if isinstance(raw, dict):
                    for k, v in raw.items():
                        if isinstance(k, str) and isinstance(v, str):
                            imported_cats[k.strip().lower()] = v.strip().lower() or "uncategorized"
            except Exception:
                imported_cats = {}

        extracted_sounds_dir = tmp / "sounds"

        def copy_file_if_exists(filename: str) -> bool:
            src = extracted_sounds_dir / filename
            if not src.exists():
                alt = tmp / filename
                if alt.exists():
                    src = alt
                else:
                    return False
            ext = src.suffix.lower()
            if ext not in ALLOWED_EXTENSIONS:
                return False
            dest = SOUNDS_DIR / filename
            dest.write_bytes(src.read_bytes())
            return True

        if imported_map:
            for name, filename in imported_map.items():
                name = name.strip().lower()
                if not name or name in sounds:
                    skipped += 1
                    continue

                ext = Path(filename).suffix.lower()
                if ext not in ALLOWED_EXTENSIONS:
                    skipped += 1
                    continue

                ok = copy_file_if_exists(filename)
                if not ok:
                    skipped += 1
                    continue

                sounds[name] = filename
                added += 1

                sound_categories[name] = "uncategorized"
                files_copied += 1

                if name in imported_meta:
                    sounds_meta[name] = imported_meta[name]
                else:
                    record_sound_added(name)

                sound_categories[name] = imported_cats.get(name, "uncategorized")

                if name in imported_vols:
                    sound_volumes[name] = float(imported_vols[name])
        else:
            candidates = []
            if extracted_sounds_dir.exists():
                candidates.extend([p for p in extracted_sounds_dir.iterdir() if p.is_file()])
            candidates.extend([p for p in tmp.iterdir() if p.is_file()])

            for p in candidates:
                ext = p.suffix.lower()
                if ext not in ALLOWED_EXTENSIONS:
                    continue

                name = p.stem.strip().lower()
                if not name or name in sounds:
                    skipped += 1
                    continue

                filename = f"{name}{ext}"
                dest = SOUNDS_DIR / filename
                dest.write_bytes(p.read_bytes())

                sounds[name] = filename
                added += 1
                files_copied += 1
                record_sound_added(name)

                if name in imported_vols:
                    sound_volumes[name] = float(imported_vols[name])

    save_sounds(sounds)
    save_sounds_meta(sounds_meta)
    save_sound_volumes(sound_volumes)

    return added, skipped, files_copied


# =========================
# Persistent refresh helper
# =========================

async def refresh_everything_after_library_change():
    # Clean up per-sound volumes for removed names (just in case)
    for k in list(sound_volumes.keys()):
        if k not in sounds:
            sound_volumes.pop(k, None)
    save_sound_volumes(sound_volumes)

    await refresh_all_persistent_soundboards()


def sweep_pending_addsound_tempfiles() -> int:
    """Remove leftover /tmp/soundboard_pending files from prior runs.

    The /addsound flow drops normalized audio into a temp dir while it waits
    for the user to pick a category. If the bot dies before the View times
    out (120s), those files leak. Clean them up at startup.
    """
    pending_dir = Path(tempfile.gettempdir()) / "soundboard_pending"
    if not pending_dir.exists():
        return 0
    removed = 0
    for p in pending_dir.iterdir():
        try:
            if p.is_file():
                p.unlink()
                removed += 1
        except Exception as e:
            log.debug("Could not remove stale pending file %s: %s", p, e)
    return removed


# =========================
# on_ready
# =========================

@bot.event
async def on_ready():
    global synced, backup_task_started

    log.info("Logged in as %s (ID: %s)", bot.user, getattr(bot.user, "id", "?"))

    try:
        n_swept = sweep_pending_addsound_tempfiles()
        if n_swept:
            log.info("Swept %d stale pending /addsound temp file(s).", n_swept)
    except Exception as e:
        log.warning("Pending sweep failed: %s", e)

    if not synced:
        await bot.tree.sync()
        synced = True
        log.info("Slash commands synced.")

    try:
        await refresh_all_persistent_soundboards()
    except Exception as e:
        log.exception("Global persistent refresh error: %s", e)

    if not backup_task_started:
        daily_backup_task.start()
        idle_disconnect_task.start()
        stats_flush_task.start()
        backup_task_started = True


# =========================
# Global slash-command error handler
# =========================

@bot.tree.error
async def on_app_command_error(
    interaction: discord.Interaction,
    error: app_commands.AppCommandError,
):
    """Catch-all so a bug never leaves the user staring at a bare
    "This interaction failed" with nothing useful in the logs."""
    if isinstance(error, app_commands.CommandOnCooldown):
        msg = f"Slow down — try again in **{error.retry_after:.1f}s**."
    elif isinstance(error, app_commands.MissingPermissions):
        msg = "You don't have permission to do that."
    elif isinstance(error, app_commands.CheckFailure):
        msg = "That command isn't available to you here."
    else:
        original = getattr(error, "original", error)
        log.exception(
            "Unhandled error in /%s: %s",
            getattr(interaction.command, "name", "?"),
            original,
            exc_info=original,
        )
        msg = "Something went wrong running that command. It's been logged."

    try:
        if interaction.response.is_done():
            await interaction.followup.send(msg, ephemeral=True)
        else:
            await interaction.response.send_message(msg, ephemeral=True)
    except Exception:
        pass


# =========================
# Slash Commands
# =========================

@bot.tree.command(name="join", description="Make the bot join your voice channel.")
async def join(interaction: discord.Interaction):
    user = interaction.user
    if not isinstance(user, discord.Member):
        await interaction.response.send_message("Couldn't determine your voice channel.", ephemeral=True)
        return

    if not user.voice or not user.voice.channel:
        await interaction.response.send_message("You must be in a voice channel first.", ephemeral=True)
        return

    guild = interaction.guild
    if guild is None:
        await interaction.response.send_message("This command only works in servers.", ephemeral=True)
        return

    voice_client = await ensure_voice_channel(guild, user.voice.channel)
    if not voice_client:
        await interaction.response.send_message(
            "Couldn't join voice. Check permissions, FFmpeg, and PyNaCl.",
            ephemeral=True
        )
        return

    await interaction.response.send_message(f"Joined {voice_client.channel.mention}", ephemeral=True)


@bot.tree.command(name="leave", description="Disconnect the bot from voice.")
async def leave(interaction: discord.Interaction):
    guild = interaction.guild
    if guild is None:
        await interaction.response.send_message("This command only works in servers.", ephemeral=True)
        return

    voice_client = guild.voice_client
    if not voice_client:
        await interaction.response.send_message("I'm not in a voice channel.", ephemeral=True)
        return

    mixer = getattr(voice_client, "mixer", None)
    if isinstance(mixer, AudioMixer):
        mixer.cleanup()

    await voice_client.disconnect()
    await interaction.response.send_message("Disconnected from voice.", ephemeral=True)


@bot.tree.command(name="stop", description="Stop any currently playing sounds.")
async def stop(interaction: discord.Interaction):
    guild = interaction.guild
    if guild is None:
        await interaction.response.send_message("This command only works in servers.", ephemeral=True)
        return

    voice_client = guild.voice_client
    if not voice_client:
        await interaction.response.send_message("I'm not in a voice channel.", ephemeral=True)
        return

    mixer = getattr(voice_client, "mixer", None)
    if isinstance(mixer, AudioMixer):
        mixer.cleanup()

    try:
        voice_client.stop()
    except Exception:
        pass

    await interaction.response.send_message("⏹️ Stopped all sounds.", ephemeral=True)


@bot.tree.command(
    name="addsound",
    description="Add a new sound from an audio file (.mp3, .wav, .ogg). Normalizes on upload."
)
@app_commands.describe(
    name="Name to use for this sound (no spaces recommended).",
    file="Audio file to upload (.mp3, .wav, .ogg)."
)
async def addsound(
    interaction: discord.Interaction,
    name: str,
    file: discord.Attachment,
):
    if not file:
        await interaction.response.send_message("You must attach a .mp3, .wav, or .ogg file.", ephemeral=True)
        return

    _, ext = os.path.splitext(file.filename)
    ext = ext.lower()

    if ext not in ALLOWED_EXTENSIONS:
        await interaction.response.send_message(
            "Unsupported file type. Allowed: .mp3, .wav, .ogg",
            ephemeral=True
        )
        return

    safe_name = name.strip().lower()
    if not is_valid_sound_name(safe_name):
        await interaction.response.send_message(
            "Please provide a valid name (no slashes, no \"..\", no special characters, "
            f"max {MAX_SOUND_NAME_LEN} chars, can't start with a dot).",
            ephemeral=True,
        )
        return

    if safe_name in sounds:
        await interaction.response.send_message("A sound with that name already exists.", ephemeral=True)
        return

    await interaction.response.defer(ephemeral=True)

    try:
        pending_dir = Path(tempfile.gettempdir()) / "soundboard_pending"
        pending_dir.mkdir(parents=True, exist_ok=True)

        normalized_filename = f"{safe_name}.wav"

        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            raw_path = tmp / f"upload{ext}"
            await file.save(raw_path)

            normalized_path = tmp / normalized_filename
            normalized_ok = await asyncio.to_thread(normalize_with_ffmpeg, raw_path, normalized_path)

            if normalized_ok and normalized_path.exists():
                final_source = normalized_path
                final_filename = normalized_filename
            else:
                final_source = raw_path
                final_filename = f"{safe_name}{ext}"

            duration = await asyncio.to_thread(get_audio_duration_seconds, final_source)
            cap = max_duration_for_guild(interaction.guild.id if interaction.guild else None)
            if duration is not None and cap > 0 and duration > cap:
                await interaction.followup.send(
                    f"That sound is **{duration:.1f}s** long, over this server's "
                    f"**{cap:.0f}s** limit for new sounds. Trim it, or ask an admin to "
                    "raise the limit with `/maxduration`.",
                    ephemeral=True,
                )
                return

            file_hash = await asyncio.to_thread(sha256_of_file, final_source)

            tmp_final = pending_dir / f"{interaction.id}_{final_filename}"
            tmp_final.write_bytes(final_source.read_bytes())

    except Exception as e:
        await interaction.followup.send(f"Failed to save/normalize file: {e}", ephemeral=True)
        return

    cats = set(categories_list) | {c for c in sound_categories.values() if isinstance(c, str) and c.strip()}
    cats = {c.strip().lower() for c in cats if isinstance(c, str) and c.strip()}
    if "uncategorized" not in cats:
        cats.add("uncategorized")
    categories = sorted(cats)

    token = int(interaction.id)
    pending_addsounds[token] = {
        "sound_name": safe_name,
        "tmp_path": str(tmp_final),
        "final_filename": final_filename,
        "sha256": file_hash,
    }

    prompt = "Pick a category for this sound (or create a new one):"
    duplicate_of = find_duplicate_sound_by_hash(file_hash)
    if duplicate_of:
        prompt = (
            f"⚠️ This sounds identical to the existing `{duplicate_of}`. "
            "You can still add it, or use `/addalias` instead.\n" + prompt
        )

    view = AddSoundCategoryView(token=token, owner_id=interaction.user.id, categories=categories)
    await interaction.followup.send(prompt, view=view, ephemeral=True)



@bot.tree.command(
    name="claim",
    description="Claim credit for an existing sound (retroactively set who added it)."
)
@app_commands.describe(
    name="Sound name to claim.",
    user="Optional: assign credit to someone else (Manage Server only)."
)
async def claim(
    interaction: discord.Interaction,
    name: str,
    user: Optional[discord.Member] = None,
):
    guild = interaction.guild
    if guild is None:
        await interaction.response.send_message("This command only works in servers.", ephemeral=True)
        return

    sound_name = (name or "").strip().lower()
    if not sound_name or sound_name not in sounds:
        await interaction.response.send_message("Unknown sound name.", ephemeral=True)
        return

    target = user or interaction.user
    is_admin = interaction.user.guild_permissions.manage_guild

    if user is not None and not is_admin:
        await interaction.response.send_message(
            "Only users with **Manage Server** can assign a sound to someone else.",
            ephemeral=True
        )
        return

    meta = sounds_meta.setdefault(sound_name, {})
    existing_uid = str(meta.get("added_by_id") or "").strip()

    # If already claimed by someone else, only admins can overwrite
    if existing_uid and existing_uid != str(target.id) and not is_admin:
        await interaction.response.send_message(
            "That sound is already claimed by someone else. Ask an admin to reassign it.",
            ephemeral=True
        )
        return

    meta.setdefault("added_at", datetime.now(timezone.utc).isoformat())
    meta["added_by_id"] = str(target.id)
    meta["added_by_name"] = getattr(target, "display_name", None) or getattr(target, "name", None) or str(target)
    meta["added_in_guild_id"] = str(guild.id)

    meta["claimed_at"] = datetime.now(timezone.utc).isoformat()
    meta["claimed_by_id"] = str(interaction.user.id)
    meta["claimed_by_name"] = getattr(interaction.user, "display_name", None) or getattr(interaction.user, "name", None) or str(interaction.user)

    save_sounds_meta(sounds_meta)

    if user is None:
        await interaction.response.send_message(f"✅ Claimed `{sound_name}` for you.", ephemeral=True)
    else:
        await interaction.response.send_message(f"✅ Assigned `{sound_name}` to {target.mention}.", ephemeral=True)


@bot.tree.command(name="listsounds", description="List all available sound names.")
async def listsounds(interaction: discord.Interaction):
    if not sounds:
        await interaction.response.send_message("No sounds have been added yet.", ephemeral=True)
        return

    names = sorted(sounds.keys())
    sound_list = ", ".join(f"`{name}`" for name in names)
    message = f"Available sounds: {sound_list}"

    # Discord's per-message cap is 2000 chars. With a large library we hit it
    # easily, so fall back to a text-file attachment.
    if len(message) <= 2000:
        await interaction.response.send_message(message, ephemeral=True)
        return

    body = "\n".join(names).encode("utf-8")
    buf = io.BytesIO(body)
    await interaction.response.send_message(
        f"Available sounds (**{len(names)}** total) — attached as a file:",
        file=discord.File(fp=buf, filename="sounds.txt"),
        ephemeral=True,
    )


@bot.tree.command(name="soundboard", description="Show the soundboard buttons (optionally filtered by category).")
@app_commands.describe(category="Optional category filter (e.g. memes, sfx, music).")
@app_commands.autocomplete(category=category_autocomplete)
async def soundboard(interaction: discord.Interaction, category: str | None = None):
    if not sounds:
        await interaction.response.send_message(
            "No sounds have been added yet. Use `/addsound`.",
            ephemeral=True
        )
        return

    cat = (category or "all").strip().lower() or "all"
    view = CategorySoundboardView(category=cat, page=0, timeout=None)

    if cat != "all" and not view.sound_names:
        await interaction.response.send_message(
            f"No sounds found in category `{cat}`. Try `/categories` to see what exists.",
            ephemeral=True
        )
        return

    await interaction.response.send_message(
        content=view.header_text(),
        view=view,
        ephemeral=False
    )


@bot.tree.command(
    name="soundboardsettings",
    description="Configure persistent soundboard behavior (pin/index)."
)
@app_commands.describe(
    pin="Whether to pin persistent soundboard messages.",
    index="Whether to post a Soundboard Index message with jump links."
)
async def soundboardsettings(
    interaction: discord.Interaction,
    pin: Optional[bool] = None,
    index: Optional[bool] = None,
):
    guild = interaction.guild
    if guild is None:
        await interaction.response.send_message("This command only works in servers.", ephemeral=True)
        return

    if not interaction.user.guild_permissions.manage_guild:
        await interaction.response.send_message(
            "You need the **Manage Server** permission to change these settings.",
            ephemeral=True
        )
        return

    if pin is None and index is None:
        cur_pin = bool(get_soundboard_option(guild.id, "pin", False))
        cur_index = bool(get_soundboard_option(guild.id, "index", True))
        await interaction.response.send_message(
            f"Persistent soundboard settings:\n"
            f"• Pin: **{cur_pin}**\n"
            f"• Index: **{cur_index}**",
            ephemeral=True
        )
        return

    if pin is not None:
        set_soundboard_option(guild.id, "pin", bool(pin))
    if index is not None:
        set_soundboard_option(guild.id, "index", bool(index))

    save_soundboard_options(soundboard_options)

    await refresh_all_persistent_soundboards()

    cur_pin = bool(get_soundboard_option(guild.id, "pin", False))
    cur_index = bool(get_soundboard_option(guild.id, "index", True))
    await interaction.response.send_message(
        f"✅ Updated settings:\n"
        f"• Pin: **{cur_pin}**\n"
        f"• Index: **{cur_index}**",
        ephemeral=True
    )


@bot.tree.command(
    name="setsoundboardchannel",
    description="Set a channel that will always contain the persistent soundboard (all pages)."
)
@app_commands.describe(channel="Text channel for the persistent soundboard.")
async def setsoundboardchannel(interaction: discord.Interaction, channel: discord.TextChannel):
    guild = interaction.guild
    if guild is None:
        await interaction.response.send_message("This command only works in servers.", ephemeral=True)
        return

    if not interaction.user.guild_permissions.manage_guild:
        await interaction.response.send_message(
            "You need the **Manage Server** permission to set this.",
            ephemeral=True
        )
        return

    old_channel_id = soundboard_channels.get(str(guild.id))
    if old_channel_id and old_channel_id != channel.id:
        old_ch = guild.get_channel(old_channel_id)
        if isinstance(old_ch, discord.TextChannel):
            try:
                await delete_tracked_persistent_messages(guild, old_ch)
            except Exception:
                pass

    soundboard_channels[str(guild.id)] = channel.id
    save_soundboard_channels(soundboard_channels)

    await refresh_all_persistent_soundboards()

    await interaction.response.send_message(
        f"Persistent soundboard channel set to {channel.mention}.",
        ephemeral=True
    )


@bot.tree.command(
    name="entrysound",
    description="Set or remove your own entry sound when you join a voice channel."
)
@app_commands.describe(sound_name="Name of the sound, or 'off' to disable.")
@app_commands.autocomplete(sound_name=sound_name_autocomplete)
async def entrysound(interaction: discord.Interaction, sound_name: str):
    user_id = str(interaction.user.id)
    safe = sound_name.strip().lower()

    if safe in {"off", "none", "disable"}:
        if user_id in entry_sounds:
            entry_sounds.pop(user_id, None)
            save_entry_sounds(entry_sounds)
            await interaction.response.send_message("Your entry sound has been removed.", ephemeral=True)
        else:
            await interaction.response.send_message("You don't have an entry sound set.", ephemeral=True)
        return

    if safe not in sounds:
        await interaction.response.send_message(
            f"No sound named `{safe}`. Use `/listsounds`.",
            ephemeral=True
        )
        return

    entry_sounds[user_id] = safe
    save_entry_sounds(entry_sounds)
    await interaction.response.send_message(f"Your entry sound has been set to **{safe}**.", ephemeral=True)


@bot.tree.command(
    name="setentrysound",
    description="Admin: set or remove another user's entry sound."
)
@app_commands.describe(
    member="User whose entry sound you want to change.",
    sound_name="Name of the sound, or 'off' to disable."
)
@app_commands.autocomplete(sound_name=sound_name_autocomplete)
async def setentrysound(interaction: discord.Interaction, member: discord.Member, sound_name: str):
    guild = interaction.guild
    if guild is None:
        await interaction.response.send_message("This command only works in servers.", ephemeral=True)
        return

    if not interaction.user.guild_permissions.manage_guild:
        await interaction.response.send_message(
            "You need the **Manage Server** permission to use this.",
            ephemeral=True
        )
        return

    user_id = str(member.id)
    safe = sound_name.strip().lower()

    if safe in {"off", "none", "disable"}:
        if user_id in entry_sounds:
            entry_sounds.pop(user_id, None)
            save_entry_sounds(entry_sounds)
            await interaction.response.send_message(
                f"{member.mention}'s entry sound has been removed.",
                ephemeral=True
            )
        else:
            await interaction.response.send_message(
                f"{member.mention} does not have an entry sound set.",
                ephemeral=True
            )
        return

    if safe not in sounds:
        await interaction.response.send_message(
            f"No sound named `{safe}`. Use `/listsounds`.",
            ephemeral=True
        )
        return

    entry_sounds[user_id] = safe
    save_entry_sounds(entry_sounds)
    await interaction.response.send_message(
        f"{member.mention}'s entry sound has been set to **{safe}**.",
        ephemeral=True
    )


@bot.tree.command(
    name="leavesound",
    description="Set or remove your own leave sound (plays when you leave voice)."
)
@app_commands.describe(sound_name="Name of the sound, or 'off' to disable.")
@app_commands.autocomplete(sound_name=sound_name_autocomplete)
async def leavesound(interaction: discord.Interaction, sound_name: str):
    user_id = str(interaction.user.id)
    safe = sound_name.strip().lower()

    if safe in {"off", "none", "disable"}:
        if user_id in leave_sounds:
            leave_sounds.pop(user_id, None)
            save_leave_sounds(leave_sounds)
            await interaction.response.send_message("Your leave sound has been removed.", ephemeral=True)
        else:
            await interaction.response.send_message("You don't have a leave sound set.", ephemeral=True)
        return

    canonical = resolve_sound_name(safe)
    if not canonical:
        await interaction.response.send_message(
            f"No sound named `{safe}`. Use `/listsounds`.",
            ephemeral=True,
        )
        return

    leave_sounds[user_id] = canonical
    save_leave_sounds(leave_sounds)
    await interaction.response.send_message(
        f"Your leave sound has been set to **{canonical}**. "
        "(Plays only when the bot is already in the channel you leave.)",
        ephemeral=True,
    )


@bot.tree.command(
    name="setleavesound",
    description="Admin: set or remove another user's leave sound."
)
@app_commands.describe(
    member="User whose leave sound you want to change.",
    sound_name="Name of the sound, or 'off' to disable."
)
@app_commands.autocomplete(sound_name=sound_name_autocomplete)
async def setleavesound(interaction: discord.Interaction, member: discord.Member, sound_name: str):
    guild = interaction.guild
    if guild is None:
        await interaction.response.send_message("This command only works in servers.", ephemeral=True)
        return

    if not interaction.user.guild_permissions.manage_guild:
        await interaction.response.send_message(
            "You need the **Manage Server** permission to use this.",
            ephemeral=True,
        )
        return

    user_id = str(member.id)
    safe = sound_name.strip().lower()

    if safe in {"off", "none", "disable"}:
        if user_id in leave_sounds:
            leave_sounds.pop(user_id, None)
            save_leave_sounds(leave_sounds)
            await interaction.response.send_message(
                f"{member.mention}'s leave sound has been removed.",
                ephemeral=True,
            )
        else:
            await interaction.response.send_message(
                f"{member.mention} does not have a leave sound set.",
                ephemeral=True,
            )
        return

    canonical = resolve_sound_name(safe)
    if not canonical:
        await interaction.response.send_message(
            f"No sound named `{safe}`. Use `/listsounds`.",
            ephemeral=True,
        )
        return

    leave_sounds[user_id] = canonical
    save_leave_sounds(leave_sounds)
    await interaction.response.send_message(
        f"{member.mention}'s leave sound has been set to **{canonical}**.",
        ephemeral=True,
    )


@bot.tree.command(
    name="entryleavecooldown",
    description="Show or set how often a user's entry/leave sound can replay. 0 disables the cooldown."
)
@app_commands.describe(
    seconds="Minimum seconds between plays of the same user's entry/leave sound. Leave empty to view. 0 disables it."
)
async def entryleavecooldown(interaction: discord.Interaction, seconds: Optional[float] = None):
    guild = interaction.guild
    if guild is None:
        await interaction.response.send_message("This command only works in servers.", ephemeral=True)
        return

    if seconds is None:
        cur = voice_event_cooldown_seconds(guild.id)
        msg = (
            "Entry/leave sounds can replay every time (cooldown disabled)."
            if cur <= 0
            else f"A user's entry/leave sound can replay at most once every **{cur:.0f}s**."
        )
        await interaction.response.send_message(msg, ephemeral=True)
        return

    if not interaction.user.guild_permissions.manage_guild:
        await interaction.response.send_message(
            "You need the **Manage Server** permission to change this.", ephemeral=True
        )
        return

    s = max(0.0, float(seconds))
    entry_leave_cooldowns[str(guild.id)] = s
    save_entry_leave_cooldowns(entry_leave_cooldowns)
    msg = (
        "✅ Entry/leave sound cooldown disabled — they'll play every time now."
        if s == 0
        else f"✅ Entry/leave sounds can now replay at most once every **{s:.0f}s** per user."
    )
    await interaction.response.send_message(msg, ephemeral=True)


@bot.tree.command(
    name="removesound",
    description="Delete a sound (removes from library + deletes the file)."
)
@app_commands.describe(name="The sound name to delete.")
@app_commands.autocomplete(name=sound_name_autocomplete)
async def removesound(interaction: discord.Interaction, name: str):
    guild = interaction.guild
    if guild is None:
        await interaction.response.send_message("This command only works in servers.", ephemeral=True)
        return

    if not interaction.user.guild_permissions.manage_guild:
        await interaction.response.send_message(
            "You need the **Manage Server** permission to delete sounds.",
            ephemeral=True
        )
        return

    sound_name = name.strip().lower()
    filename = sounds.get(sound_name)
    if not filename:
        await interaction.response.send_message(f"No sound named `{sound_name}`.", ephemeral=True)
        return

    sounds.pop(sound_name, None)
    save_sounds(sounds)

    removed_entries = 0
    to_delete = [uid for uid, s in entry_sounds.items() if s == sound_name]
    for uid in to_delete:
        entry_sounds.pop(uid, None)
        removed_entries += 1
    if removed_entries:
        save_entry_sounds(entry_sounds)

    # Same for leave sounds.
    removed_leaves = 0
    for uid in [uid for uid, s in leave_sounds.items() if s == sound_name]:
        leave_sounds.pop(uid, None)
        removed_leaves += 1
    if removed_leaves:
        save_leave_sounds(leave_sounds)

    # Strip from favorites lists.
    fav_changed = False
    for uid, lst in favorites.items():
        if sound_name in lst:
            favorites[uid] = [s for s in lst if s != sound_name]
            fav_changed = True
    if fav_changed:
        save_favorites(favorites)

    # Drop any aliases pointing at this sound.
    al_changed = False
    for a, t in list(aliases.items()):
        if t == sound_name:
            aliases.pop(a)
            al_changed = True
    if al_changed:
        save_aliases(aliases)

    # And per-sound cooldown.
    if sound_name in sound_cooldowns:
        sound_cooldowns.pop(sound_name, None)
        save_sound_cooldowns(sound_cooldowns)

    sound_stats.pop(sound_name, None)
    save_sound_stats(sound_stats)
    for uid, bucket in list(user_sound_stats.items()):
        if sound_name in bucket:
            bucket.pop(sound_name, None)
    save_user_stats(user_sound_stats)

    sounds_meta.pop(sound_name, None)
    save_sounds_meta(sounds_meta)

    sound_categories.pop(sound_name, None)
    save_sound_categories(sound_categories)

    sound_volumes.pop(sound_name, None)
    save_sound_volumes(sound_volumes)

    # Soft-delete: move the file to sounds/.trash so /restore can recover it.
    file_path = SOUNDS_DIR / filename
    moved_to_trash = False
    try:
        TRASH_DIR.mkdir(parents=True, exist_ok=True)
        if file_path.exists():
            target = TRASH_DIR / filename
            # If a clashing filename is already in trash, suffix with timestamp.
            if target.exists():
                stem = Path(filename).stem
                ext = Path(filename).suffix
                stamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
                target = TRASH_DIR / f"{stem}__{stamp}{ext}"
            file_path.rename(target)
            moved_to_trash = True
            trash_meta[sound_name] = {
                "filename": target.name,
                "category": sound_categories.get(sound_name, "uncategorized"),
                "deleted_at": datetime.now(timezone.utc).isoformat(),
                "deleted_by_id": str(interaction.user.id),
                "deleted_by_name": getattr(interaction.user, "display_name", str(interaction.user)),
            }
            save_trash_meta(trash_meta)
    except Exception as e:
        log.warning("Failed to move sound file %s to trash: %s", file_path, e)

    record_audit(
        "remove_sound",
        actor_id=str(interaction.user.id),
        actor_name=getattr(interaction.user, "display_name", str(interaction.user)),
        guild_id=str(guild.id),
        sound=sound_name,
        moved_to_trash=moved_to_trash,
    )

    await refresh_everything_after_library_change()

    msg = f"🗑️ Removed **{sound_name}**."
    msg += " (moved to trash — `/restore` to bring it back)." if moved_to_trash else " File missing."
    if removed_entries:
        msg += f" Cleared {removed_entries} entry sound(s)."

    await interaction.response.send_message(msg, ephemeral=True)


@bot.tree.command(name="setcategory", description="Set or change a sound's category.")
@app_commands.describe(name="Sound name", category="New category name")
@app_commands.autocomplete(name=sound_name_autocomplete)
@app_commands.autocomplete(category=category_autocomplete)
async def setcategory(interaction: discord.Interaction, name: str, category: str):
    guild = interaction.guild
    if guild is None:
        await interaction.response.send_message("This command only works in servers.", ephemeral=True)
        return

    sound_name = name.strip().lower()
    if sound_name not in sounds:
        await interaction.response.send_message(f"No sound named `{sound_name}`.", ephemeral=True)
        return

    # Allow server managers OR the original uploader of the sound
    meta = sounds_meta.get(sound_name, {}) if isinstance(sounds_meta, dict) else {}
    added_by_id = str(meta.get("added_by_id")) if isinstance(meta, dict) else ""
    is_uploader = added_by_id and added_by_id == str(interaction.user.id)

    if not interaction.user.guild_permissions.manage_guild and not is_uploader:
        await interaction.response.send_message(
            "You need **Manage Server**, or you must be the person who originally added this sound.",
            ephemeral=True
        )
        return

    cat = (category or "").strip().lower() or "uncategorized"
    sound_categories[sound_name] = cat
    save_sound_categories(sound_categories)
    categories_list.add(cat)
    save_categories(categories_list)

    await interaction.response.send_message(f"✅ Set category for **{sound_name}** to `{cat}`.", ephemeral=True)
    await refresh_everything_after_library_change()


@bot.tree.command(name="categories", description="List all categories and how many sounds are in each.")
async def categories(interaction: discord.Interaction):
    all_cats = set(categories_list)
    all_cats |= {c for c in sound_categories.values() if isinstance(c, str) and c.strip()}
    if "uncategorized" not in all_cats:
        all_cats.add("uncategorized")

    counts: dict[str, int] = {c: 0 for c in all_cats}
    for s in sounds.keys():
        c = (sound_categories.get(s, "uncategorized") or "uncategorized").strip().lower()
        counts[c] = counts.get(c, 0) + 1

    lines = [f"`{c}` — **{counts.get(c, 0)}**" for c in sorted(counts.keys(), key=lambda c: (-counts.get(c, 0), c))]
    msg = "📂 **Categories**\n" + "\n".join(lines)
    await interaction.response.send_message(msg, ephemeral=True)


class CreateCategoryModal(discord.ui.Modal, title="Create a category"):
    category_name = discord.ui.TextInput(
        label="Category name",
        placeholder="e.g. memes, sfx, music",
        required=True,
        max_length=32,
    )

    def __init__(self, on_submit_callback):
        super().__init__()
        self._cb = on_submit_callback

    async def on_submit(self, interaction: discord.Interaction):
        await self._cb(interaction, str(self.category_name.value))


@bot.tree.command(name="createcategory", description="Create a new category (anyone can do this).")
@app_commands.describe(name="New category name")
async def createcategory(interaction: discord.Interaction, name: str | None = None):
    if not name:
        async def _handle(inter: discord.Interaction, raw: str):
            cat = (raw or "").strip().lower()
            if not cat:
                await inter.response.send_message("Please provide a valid category name.", ephemeral=True)
                return
            categories_list.add(cat)
            save_categories(categories_list)
            await inter.response.send_message(f"✅ Created category `{cat}`.", ephemeral=True)

        await interaction.response.send_modal(CreateCategoryModal(_handle))
        return

    cat = (name or "").strip().lower()
    if not cat:
        await interaction.response.send_message("Please provide a valid category name.", ephemeral=True)
        return

    categories_list.add(cat)
    save_categories(categories_list)
    await interaction.response.send_message(f"✅ Created category `{cat}`.", ephemeral=True)


@bot.tree.command(
    name="volume",
    description="Show or set the server-wide soundboard playback volume."
)
@app_commands.describe(level="Volume from 0.0 to 2.0 (1.0 = normal). Leave empty to view.")
async def volume(interaction: discord.Interaction, level: Optional[float] = None):
    guild = interaction.guild
    if guild is None:
        await interaction.response.send_message("This command only works in servers.", ephemeral=True)
        return

    gid = str(guild.id)

    if level is None:
        current = float(volumes.get(gid, 1.0))
        await interaction.response.send_message(
            f"🔊 Current server volume is **{current:.2f}** (1.00 = normal).",
            ephemeral=True
        )
        return

    if not interaction.user.guild_permissions.manage_guild:
        await interaction.response.send_message(
            "You need the **Manage Server** permission to change server volume.",
            ephemeral=True
        )
        return

    level = max(0.0, min(2.0, float(level)))
    volumes[gid] = level
    save_volumes(volumes)

    vc = guild.voice_client
    if vc:
        mixer = getattr(vc, "mixer", None)
        if isinstance(mixer, AudioMixer):
            mixer.volume = level

    await interaction.response.send_message(
        f"✅ Server volume set to **{level:.2f}**.",
        ephemeral=True
    )


@bot.tree.command(
    name="soundvolume",
    description="Show or set per-sound volume (applies before mixing)."
)
@app_commands.describe(
    name="Sound name.",
    level="Volume from 0.0 to 2.0 (1.0 = normal). Leave empty to view."
)
@app_commands.autocomplete(name=sound_name_autocomplete)
async def soundvolume(
    interaction: discord.Interaction,
    name: str,
    level: Optional[float] = None
):
    guild = interaction.guild
    if guild is None:
        await interaction.response.send_message("This command only works in servers.", ephemeral=True)
        return

    sound_name = name.strip().lower()
    if sound_name not in sounds:
        await interaction.response.send_message(f"No sound named `{sound_name}`.", ephemeral=True)
        return

    if level is None:
        cur = float(sound_volumes.get(sound_name, 1.0))
        await interaction.response.send_message(
            f"🎚️ Per-sound volume for `{sound_name}` is **{cur:.2f}**.",
            ephemeral=True
        )
        return

    if not interaction.user.guild_permissions.manage_guild:
        await interaction.response.send_message(
            "You need the **Manage Server** permission to change per-sound volume.",
            ephemeral=True
        )
        return

    level = max(0.0, min(2.0, float(level)))
    sound_volumes[sound_name] = level
    save_sound_volumes(sound_volumes)

    await interaction.response.send_message(
        f"✅ Per-sound volume for `{sound_name}` set to **{level:.2f}**.",
        ephemeral=True
    )


@bot.tree.command(
    name="setbackupchannel",
    description="Set the channel where daily backups will be uploaded."
)
@app_commands.describe(channel="Text channel for backups.")
async def setbackupchannel(interaction: discord.Interaction, channel: discord.TextChannel):
    guild = interaction.guild
    if guild is None:
        await interaction.response.send_message("This command only works in servers.", ephemeral=True)
        return

    if not interaction.user.guild_permissions.manage_guild:
        await interaction.response.send_message(
            "You need the **Manage Server** permission to set backups.",
            ephemeral=True
        )
        return

    backup_channels[str(guild.id)] = channel.id
    save_backup_channels(backup_channels)
    await interaction.response.send_message(f"✅ Backup channel set to {channel.mention}.", ephemeral=True)


@bot.tree.command(
    name="backup",
    description="Create a zip backup of the bot files and upload it."
)
@app_commands.describe(channel="Optional override channel for this backup.")
async def backup(interaction: discord.Interaction, channel: Optional[discord.TextChannel] = None):
    guild = interaction.guild
    if guild is None:
        await interaction.response.send_message("This command only works in servers.", ephemeral=True)
        return

    if not interaction.user.guild_permissions.manage_guild:
        await interaction.response.send_message(
            "You need the **Manage Server** permission to run a backup.",
            ephemeral=True
        )
        return

    await interaction.response.defer(ephemeral=True)

    target = channel
    if target is None:
        cid = backup_channels.get(str(guild.id))
        if cid:
            ch = guild.get_channel(cid)
            if isinstance(ch, discord.TextChannel):
                target = ch

    if target is None:
        await interaction.followup.send(
            "No backup channel set. Use `/setbackupchannel` or pass a channel to `/backup`.",
            ephemeral=True
        )
        return

    try:
        await upload_backup_to_channel(target)
        await interaction.followup.send(f"✅ Backup uploaded to {target.mention}.", ephemeral=True)
    except Exception as e:
        await interaction.followup.send(f"Backup failed: {e}", ephemeral=True)


# =========================
# Analytics commands
# =========================

@bot.tree.command(name="topsounds", description="Show the most played sounds.")
async def topsounds(interaction: discord.Interaction):
    if not sound_stats:
        await interaction.response.send_message("No sound plays recorded yet.", ephemeral=False)
        return

    top = sorted(sound_stats.items(), key=lambda kv: kv[1], reverse=True)[:20]
    lines = [f"**{i+1}.** `{name}` — {count}" for i, (name, count) in enumerate(top)]
    await interaction.response.send_message("🏆 Top sounds:\n" + "\n".join(lines), ephemeral=False)


@bot.tree.command(name="mytopsounds", description="Show your most played sounds.")
async def mytopsounds(interaction: discord.Interaction):
    uid = str(interaction.user.id)
    bucket = user_sound_stats.get(uid, {})
    if not bucket:
        await interaction.response.send_message("You haven't played any sounds yet.", ephemeral=True)
        return

    top = sorted(bucket.items(), key=lambda kv: kv[1], reverse=True)[:20]
    lines = [f"**{i+1}.** `{name}` — {count}" for i, (name, count) in enumerate(top)]
    await interaction.response.send_message("🎧 Your top sounds:\n" + "\n".join(lines), ephemeral=True)


@bot.tree.command(name="recentlyadded", description="Show recently added sounds.")
async def recentlyadded(interaction: discord.Interaction):
    if not sounds_meta:
        await interaction.response.send_message("No metadata yet. Add a sound first.", ephemeral=True)
        return

    items = [(name, str(meta.get("added_at", ""))) for name, meta in sounds_meta.items()]
    items.sort(key=lambda x: x[1], reverse=True)
    items = items[:10]

    lines = []
    for i, (name, ts) in enumerate(items):
        nice = ts.replace("T", " ").replace("+00:00", " UTC") if ts else "unknown time"
        lines.append(f"**{i+1}.** `{name}` — {nice}")

    await interaction.response.send_message("🆕 Recently added:\n" + "\n".join(lines), ephemeral=True)



@bot.tree.command(name="topadders", description="Show who has added the most sounds (top 20).")
async def topadders(interaction: discord.Interaction):
    guild = interaction.guild
    if guild is None:
        await interaction.response.send_message("This command only works in servers.", ephemeral=True)
        return

    # Count sounds credited to each user in this guild.
    counts: dict[str, int] = {}
    for sound_name in sounds.keys():
        meta = sounds_meta.get(sound_name, {})
        uid = str(meta.get("added_by_id") or "").strip()
        if not uid:
            continue

        gid = str(meta.get("added_in_guild_id") or "").strip()
        # Include sounds without a recorded guild id (older entries) as "local" to this guild.
        if gid and gid != str(guild.id):
            continue

        counts[uid] = counts.get(uid, 0) + 1

    if not counts:
        await interaction.response.send_message(
            "No credited adds yet. New sounds are credited automatically, and you can use `/claim` on older sounds.",
            ephemeral=False
        )
        return

    top = sorted(counts.items(), key=lambda kv: kv[1], reverse=True)[:20]

    lines = []
    for i, (uid, n) in enumerate(top):
        mention = f"<@{uid}>"
        lines.append(f"**{i+1}.** {mention} — {n} sound{'s' if n != 1 else ''}")

    await interaction.response.send_message("🏆 Top sound adders:\n" + "\n".join(lines), ephemeral=False)


# =========================
# Sharing & portability
# =========================

@bot.tree.command(name="exportsounds", description="Export the sound library as a zip.")
async def exportsounds(interaction: discord.Interaction):
    guild = interaction.guild
    if guild is None:
        await interaction.response.send_message("This command only works in servers.", ephemeral=True)
        return

    if not interaction.user.guild_permissions.manage_guild:
        await interaction.response.send_message(
            "You need the **Manage Server** permission to export sounds.",
            ephemeral=True
        )
        return

    if not sounds:
        await interaction.response.send_message("No sounds to export yet.", ephemeral=True)
        return

    await interaction.response.defer(ephemeral=True)

    # Build off the event loop — zipping the sounds dir can be slow.
    buf = await asyncio.to_thread(build_sounds_export_zip)
    timestamp = datetime.now(timezone.utc).strftime("%Y-%m-%d_%H-%M-%S_UTC")
    filename = f"sounds_export_{timestamp}.zip"

    size = buf.getbuffer().nbytes
    limit = _guild_upload_limit_bytes(guild)
    if size > limit:
        await interaction.followup.send(
            f"⚠️ Export is **{size / (1024*1024):.1f} MiB**, which exceeds this server's "
            f"upload limit (~{limit / (1024*1024):.1f} MiB). Try removing some sounds first.",
            ephemeral=True,
        )
        return

    try:
        await interaction.followup.send(
            content="📦 Sound library export:",
            file=discord.File(fp=buf, filename=filename),
            ephemeral=True
        )
    except Exception as e:
        await interaction.followup.send(f"Export failed: {e}", ephemeral=True)


@bot.tree.command(name="importsounds", description="Import sounds from a zip export.")
@app_commands.describe(file="A zip created by /exportsounds (or containing audio files).")
async def importsounds(interaction: discord.Interaction, file: discord.Attachment):
    guild = interaction.guild
    if guild is None:
        await interaction.response.send_message("This command only works in servers.", ephemeral=True)
        return

    if not interaction.user.guild_permissions.manage_guild:
        await interaction.response.send_message(
            "You need the **Manage Server** permission to import sounds.",
            ephemeral=True
        )
        return

    if not file:
        await interaction.response.send_message("Please attach a zip file.", ephemeral=True)
        return

    if not file.filename.lower().endswith(".zip"):
        await interaction.response.send_message("That doesn't look like a .zip file.", ephemeral=True)
        return

    await interaction.response.defer(ephemeral=True)

    try:
        data = await file.read()
        added, skipped, files_copied = await import_sounds_from_zip_bytes(data)

        await refresh_everything_after_library_change()

        await interaction.followup.send(
            f"✅ Import complete. Added **{added}**, skipped **{skipped}**. Files copied: **{files_copied}**.",
            ephemeral=True
        )
    except Exception as e:
        await interaction.followup.send(f"Import failed: {e}", ephemeral=True)


# =========================
# Library management
# =========================

async def _can_manage_sound(interaction: discord.Interaction, sound_name: str) -> bool:
    """Manage Server users, OR the original uploader of the sound."""
    if interaction.user.guild_permissions.manage_guild:
        return True
    meta = sounds_meta.get(sound_name) or {}
    return str(meta.get("added_by_id") or "") == str(interaction.user.id)


@bot.tree.command(name="renamesound", description="Rename a sound, preserving stats and credit.")
@app_commands.describe(name="Existing sound name.", new_name="New name for the sound.")
@app_commands.autocomplete(name=sound_name_autocomplete)
async def renamesound(interaction: discord.Interaction, name: str, new_name: str):
    guild = interaction.guild
    if guild is None:
        await interaction.response.send_message("This command only works in servers.", ephemeral=True)
        return

    old = name.strip().lower()
    new = new_name.strip().lower()

    if old not in sounds:
        await interaction.response.send_message(f"No sound named `{old}`.", ephemeral=True)
        return

    if not is_valid_sound_name(new):
        await interaction.response.send_message(
            "Invalid new name (no slashes, no \"..\", no special characters, "
            f"max {MAX_SOUND_NAME_LEN} chars, can't start with a dot).",
            ephemeral=True,
        )
        return

    if new == old:
        await interaction.response.send_message("That's already the name.", ephemeral=True)
        return

    if new in sounds or new in aliases:
        await interaction.response.send_message(
            f"`{new}` is already in use as a sound or alias.", ephemeral=True
        )
        return

    if not await _can_manage_sound(interaction, old):
        await interaction.response.send_message(
            "You need **Manage Server** or to be the sound's original uploader.",
            ephemeral=True,
        )
        return

    # Rename the underlying file too, so disk and JSON stay in sync.
    old_filename = sounds[old]
    old_path = SOUNDS_DIR / old_filename
    new_ext = Path(old_filename).suffix
    new_filename = f"{new}{new_ext}"
    new_path = SOUNDS_DIR / new_filename

    if new_path.exists():
        await interaction.response.send_message(
            f"A file named `{new_filename}` already exists on disk.", ephemeral=True
        )
        return

    try:
        if old_path.exists():
            old_path.rename(new_path)
    except Exception as e:
        await interaction.response.send_message(f"Could not rename file: {e}", ephemeral=True)
        return

    # Update every dict that keys by sound name.
    sounds.pop(old)
    sounds[new] = new_filename
    save_sounds(sounds)

    if old in sound_categories:
        sound_categories[new] = sound_categories.pop(old)
        save_sound_categories(sound_categories)

    if old in sound_volumes:
        sound_volumes[new] = sound_volumes.pop(old)
        save_sound_volumes(sound_volumes)

    if old in sounds_meta:
        sounds_meta[new] = sounds_meta.pop(old)
        save_sounds_meta(sounds_meta)

    if old in sound_stats:
        sound_stats[new] = sound_stats.pop(old)
        save_sound_stats(sound_stats)

    for uid, bucket in user_sound_stats.items():
        if old in bucket:
            bucket[new] = bucket.pop(old)
    save_user_stats(user_sound_stats)

    if old in sound_cooldowns:
        sound_cooldowns[new] = sound_cooldowns.pop(old)
        save_sound_cooldowns(sound_cooldowns)

    # Re-target entry/leave sound assignments.
    for d, saver in ((entry_sounds, save_entry_sounds), (leave_sounds, save_leave_sounds)):
        changed = False
        for uid, sn in list(d.items()):
            if sn == old:
                d[uid] = new
                changed = True
        if changed:
            saver(d)

    # Re-target favorites.
    for uid, lst in favorites.items():
        if old in lst:
            favorites[uid] = [new if x == old else x for x in lst]
    save_favorites(favorites)

    # Re-target aliases that point at this sound.
    changed_aliases = False
    for a, target in list(aliases.items()):
        if target == old:
            aliases[a] = new
            changed_aliases = True
    if changed_aliases:
        save_aliases(aliases)

    record_audit(
        "rename_sound",
        actor_id=str(interaction.user.id),
        actor_name=getattr(interaction.user, "display_name", str(interaction.user)),
        guild_id=str(guild.id),
        old_name=old,
        new_name=new,
    )

    await interaction.response.send_message(
        f"✅ Renamed `{old}` → `{new}`.", ephemeral=True
    )
    await refresh_everything_after_library_change()


@bot.tree.command(
    name="replacefile",
    description="Replace a sound's audio file (keeps name, stats, category)."
)
@app_commands.describe(name="Existing sound to replace.", file="New audio file.")
@app_commands.autocomplete(name=sound_name_autocomplete)
async def replacefile(interaction: discord.Interaction, name: str, file: discord.Attachment):
    guild = interaction.guild
    if guild is None:
        await interaction.response.send_message("This command only works in servers.", ephemeral=True)
        return

    sound_name = name.strip().lower()
    if sound_name not in sounds:
        await interaction.response.send_message(f"No sound named `{sound_name}`.", ephemeral=True)
        return

    if not await _can_manage_sound(interaction, sound_name):
        await interaction.response.send_message(
            "You need **Manage Server** or to be the sound's original uploader.",
            ephemeral=True,
        )
        return

    _, ext = os.path.splitext(file.filename)
    ext = ext.lower()
    if ext not in ALLOWED_EXTENSIONS:
        await interaction.response.send_message(
            "Unsupported file type. Allowed: .mp3, .wav, .ogg", ephemeral=True
        )
        return

    await interaction.response.defer(ephemeral=True)

    try:
        with tempfile.TemporaryDirectory() as tmpdir:
            tmp = Path(tmpdir)
            raw_path = tmp / f"upload{ext}"
            await file.save(raw_path)

            normalized_path = tmp / f"{sound_name}.wav"
            normalized_ok = await asyncio.to_thread(normalize_with_ffmpeg, raw_path, normalized_path)

            old_filename = sounds[sound_name]

            if normalized_ok and normalized_path.exists():
                final_source = normalized_path
                new_filename = f"{sound_name}.wav"
            else:
                final_source = raw_path
                new_filename = f"{sound_name}{ext}"

            duration = await asyncio.to_thread(get_audio_duration_seconds, final_source)
            cap = max_duration_for_guild(guild.id)
            if duration is not None and cap > 0 and duration > cap:
                await interaction.followup.send(
                    f"That sound is **{duration:.1f}s** long, over this server's "
                    f"**{cap:.0f}s** limit. Trim it, or ask an admin to raise the limit "
                    "with `/maxduration`.",
                    ephemeral=True,
                )
                return

            file_hash = await asyncio.to_thread(sha256_of_file, final_source)
            (SOUNDS_DIR / new_filename).write_bytes(final_source.read_bytes())
    except Exception as e:
        await interaction.followup.send(f"Failed to save/normalize file: {e}", ephemeral=True)
        return

    # Remove the old file if its filename differs.
    if old_filename != new_filename:
        try:
            (SOUNDS_DIR / old_filename).unlink(missing_ok=True)
        except Exception as e:
            log.warning("Could not unlink old file %s: %s", old_filename, e)

    sounds[sound_name] = new_filename
    save_sounds(sounds)

    sounds_meta.setdefault(sound_name, {})["sha256"] = file_hash
    save_sounds_meta(sounds_meta)

    record_audit(
        "replace_file",
        actor_id=str(interaction.user.id),
        actor_name=getattr(interaction.user, "display_name", str(interaction.user)),
        guild_id=str(guild.id),
        sound=sound_name,
        old_filename=old_filename,
        new_filename=new_filename,
    )

    await interaction.followup.send(
        f"✅ Replaced audio for **{sound_name}**.", ephemeral=True
    )
    await refresh_everything_after_library_change()


@bot.tree.command(name="movecategory", description="Move all sounds from one category to another (or merge).")
@app_commands.describe(source="Category to move sounds out of.", destination="Destination category.")
@app_commands.autocomplete(source=category_autocomplete)
@app_commands.autocomplete(destination=category_autocomplete)
async def movecategory(interaction: discord.Interaction, source: str, destination: str):
    guild = interaction.guild
    if guild is None:
        await interaction.response.send_message("This command only works in servers.", ephemeral=True)
        return

    if not interaction.user.guild_permissions.manage_guild:
        await interaction.response.send_message(
            "You need **Manage Server** to move categories.", ephemeral=True
        )
        return

    src = (source or "").strip().lower()
    dst = (destination or "").strip().lower() or "uncategorized"
    if not src:
        await interaction.response.send_message("Source category is required.", ephemeral=True)
        return
    if src == dst:
        await interaction.response.send_message("Source and destination are the same.", ephemeral=True)
        return

    moved = 0
    for s, c in list(sound_categories.items()):
        if (c or "uncategorized").strip().lower() == src:
            sound_categories[s] = dst
            moved += 1
    save_sound_categories(sound_categories)
    categories_list.add(dst)
    save_categories(categories_list)

    record_audit(
        "move_category",
        actor_id=str(interaction.user.id),
        actor_name=getattr(interaction.user, "display_name", str(interaction.user)),
        guild_id=str(guild.id),
        source=src,
        destination=dst,
        moved=moved,
    )

    await interaction.response.send_message(
        f"✅ Moved **{moved}** sound(s) from `{src}` to `{dst}`.", ephemeral=True
    )
    await refresh_everything_after_library_change()


@bot.tree.command(name="addalias", description="Add an alternate name (alias) for an existing sound.")
@app_commands.describe(alias="The alias to register.", target="The existing sound to alias.")
@app_commands.autocomplete(target=sound_name_autocomplete)
async def addalias(interaction: discord.Interaction, alias: str, target: str):
    a = alias.strip().lower()
    t = target.strip().lower()

    if not is_valid_sound_name(a):
        await interaction.response.send_message(
            "Invalid alias (same rules as sound names).", ephemeral=True
        )
        return
    if t not in sounds:
        await interaction.response.send_message(f"No sound named `{t}`.", ephemeral=True)
        return
    if a in sounds:
        await interaction.response.send_message(
            f"`{a}` is already a real sound name.", ephemeral=True
        )
        return
    if a in aliases:
        await interaction.response.send_message(
            f"`{a}` is already an alias for `{aliases[a]}`.", ephemeral=True
        )
        return

    if not await _can_manage_sound(interaction, t):
        await interaction.response.send_message(
            "You need **Manage Server** or to be the sound's original uploader.",
            ephemeral=True,
        )
        return

    aliases[a] = t
    save_aliases(aliases)
    record_audit(
        "add_alias",
        actor_id=str(interaction.user.id),
        actor_name=getattr(interaction.user, "display_name", str(interaction.user)),
        guild_id=str(interaction.guild.id) if interaction.guild else None,
        alias=a,
        target=t,
    )
    await interaction.response.send_message(
        f"✅ Added alias `{a}` → `{t}`.", ephemeral=True
    )


async def alias_autocomplete(
    interaction: discord.Interaction, current: str
) -> list[app_commands.Choice[str]]:
    cur = (current or "").lower()
    items = sorted(aliases.keys())
    if cur:
        items = [a for a in items if cur in a]
    return [app_commands.Choice(name=a, value=a) for a in items[:25]]


@bot.tree.command(name="removealias", description="Remove an alias.")
@app_commands.describe(alias="The alias to remove.")
@app_commands.autocomplete(alias=alias_autocomplete)
async def removealias(interaction: discord.Interaction, alias: str):
    a = alias.strip().lower()
    target = aliases.get(a)
    if not target:
        await interaction.response.send_message(f"`{a}` isn't an alias.", ephemeral=True)
        return

    if not interaction.user.guild_permissions.manage_guild and not await _can_manage_sound(
        interaction, target
    ):
        await interaction.response.send_message(
            "You need **Manage Server** or to be the sound's original uploader.",
            ephemeral=True,
        )
        return

    aliases.pop(a)
    save_aliases(aliases)
    record_audit(
        "remove_alias",
        actor_id=str(interaction.user.id),
        actor_name=getattr(interaction.user, "display_name", str(interaction.user)),
        guild_id=str(interaction.guild.id) if interaction.guild else None,
        alias=a,
        target=target,
    )
    await interaction.response.send_message(f"✅ Removed alias `{a}`.", ephemeral=True)


@bot.tree.command(name="listaliases", description="List all aliases.")
async def listaliases(interaction: discord.Interaction):
    if not aliases:
        await interaction.response.send_message("No aliases set.", ephemeral=True)
        return
    lines = [f"`{a}` → `{t}`" for a, t in sorted(aliases.items())]
    body = "🔗 **Aliases**\n" + "\n".join(lines)
    if len(body) <= 2000:
        await interaction.response.send_message(body, ephemeral=True)
    else:
        buf = io.BytesIO("\n".join(lines).encode("utf-8"))
        await interaction.response.send_message(
            f"Aliases (**{len(aliases)}** total) — attached as a file:",
            file=discord.File(fp=buf, filename="aliases.txt"),
            ephemeral=True,
        )


@bot.tree.command(name="soundcooldown", description="Set or clear a per-sound cooldown (seconds).")
@app_commands.describe(name="Sound name.", seconds="Cooldown in seconds. 0 disables.")
@app_commands.autocomplete(name=sound_name_autocomplete)
async def soundcooldown(interaction: discord.Interaction, name: str, seconds: float):
    if not interaction.user.guild_permissions.manage_guild:
        await interaction.response.send_message(
            "You need **Manage Server** to set cooldowns.", ephemeral=True
        )
        return
    sn = name.strip().lower()
    if sn not in sounds:
        await interaction.response.send_message(f"No sound named `{sn}`.", ephemeral=True)
        return
    secs = max(0.0, float(seconds))
    if secs == 0:
        sound_cooldowns.pop(sn, None)
    else:
        sound_cooldowns[sn] = secs
    save_sound_cooldowns(sound_cooldowns)
    record_audit(
        "set_sound_cooldown",
        actor_id=str(interaction.user.id),
        actor_name=getattr(interaction.user, "display_name", str(interaction.user)),
        guild_id=str(interaction.guild.id) if interaction.guild else None,
        sound=sn,
        seconds=secs,
    )
    msg = f"✅ Cleared cooldown for `{sn}`." if secs == 0 else f"✅ `{sn}` cooldown set to **{secs:.1f}s**."
    await interaction.response.send_message(msg, ephemeral=True)


@bot.tree.command(name="usercooldown", description="Set per-user spam cooldown (seconds) for this server.")
@app_commands.describe(seconds="Cooldown between any two button plays per user. 0 disables.")
async def usercooldown(interaction: discord.Interaction, seconds: float):
    guild = interaction.guild
    if guild is None:
        await interaction.response.send_message("This command only works in servers.", ephemeral=True)
        return
    if not interaction.user.guild_permissions.manage_guild:
        await interaction.response.send_message(
            "You need **Manage Server** to change this.", ephemeral=True
        )
        return
    secs = max(0.0, float(seconds))
    if secs == 0:
        user_play_cooldowns.pop(str(guild.id), None)
    else:
        user_play_cooldowns[str(guild.id)] = secs
    save_user_play_cooldowns(user_play_cooldowns)
    msg = (
        "✅ Per-user cooldown disabled."
        if secs == 0
        else f"✅ Per-user cooldown set to **{secs:.1f}s**."
    )
    await interaction.response.send_message(msg, ephemeral=True)


# =========================
# Discovery & playback control
# =========================

import random  # noqa: E402  (intentionally late — used only by /random)


@bot.tree.command(name="random", description="Play a random sound (optionally from a category).")
@app_commands.describe(category="Optional category filter.")
@app_commands.autocomplete(category=category_autocomplete)
async def random_cmd(interaction: discord.Interaction, category: Optional[str] = None):
    user = interaction.user
    guild = interaction.guild
    if guild is None or not isinstance(user, discord.Member):
        await interaction.response.send_message("This command only works in servers.", ephemeral=True)
        return
    if not user.voice or not user.voice.channel:
        await interaction.response.send_message("Join a voice channel first.", ephemeral=True)
        return

    candidates = list(sounds.keys())
    if category:
        cat = category.strip().lower()
        candidates = [s for s in candidates if (sound_categories.get(s, "uncategorized") or "").lower() == cat]

    if not candidates:
        await interaction.response.send_message("No sounds match.", ephemeral=True)
        return

    pick = random.choice(candidates)
    result = await play_overlapping_sound(guild, user.voice.channel, pick, user=user)

    if result == PlayResult.OK:
        await interaction.response.send_message(f"🎲 Playing `{pick}`.", ephemeral=True)
    else:
        await interaction.response.send_message(
            f"Couldn't play `{pick}` ({result}).", ephemeral=True
        )


@bot.tree.command(name="preview", description="DM yourself a sound file so you can listen privately.")
@app_commands.describe(name="Sound name to preview.")
@app_commands.autocomplete(name=sound_name_autocomplete)
async def preview(interaction: discord.Interaction, name: str):
    canonical = resolve_sound_name(name)
    if not canonical:
        await interaction.response.send_message(f"No sound named `{name}`.", ephemeral=True)
        return

    filename = sounds.get(canonical)
    if not filename:
        await interaction.response.send_message("Sound is missing on disk.", ephemeral=True)
        return

    path = SOUNDS_DIR / filename
    if not path.exists():
        await interaction.response.send_message("Sound file not found.", ephemeral=True)
        return

    size = path.stat().st_size
    # DMs use a smaller upload limit; fall back if too big.
    if size > 10 * 1024 * 1024:
        await interaction.response.send_message(
            "That sound is too large to DM.", ephemeral=True
        )
        return

    try:
        await interaction.user.send(
            content=f"🎧 Preview: **{canonical}**",
            file=discord.File(fp=str(path), filename=filename),
        )
    except discord.Forbidden:
        await interaction.response.send_message(
            "I can't DM you — check your privacy settings.", ephemeral=True
        )
        return
    except Exception as e:
        await interaction.response.send_message(f"Preview failed: {e}", ephemeral=True)
        return

    if not interaction.response.is_done():
        await interaction.response.send_message("✅ Sent in DM.", ephemeral=True)


@bot.tree.command(name="search", description="Find sounds by name substring.")
@app_commands.describe(query="Search text.")
async def search(interaction: discord.Interaction, query: str):
    q = (query or "").strip().lower()
    if not q:
        await interaction.response.send_message("Type a search query.", ephemeral=True)
        return

    name_hits = [s for s in sorted(sounds.keys()) if q in s]
    alias_hits = [(a, t) for a, t in sorted(aliases.items()) if q in a and t in sounds]

    if not name_hits and not alias_hits:
        await interaction.response.send_message(f"No matches for `{q}`.", ephemeral=True)
        return

    if name_hits:
        view = SoundboardView(name_hits, page=0, show_nav=True, timeout=None)
        header = f"🔎 **{len(name_hits)}** match(es) for `{q}` (page 1/{view.page_count}):"
        if alias_hits:
            extra_lines = [f"  • alias `{a}` → `{t}`" for a, t in alias_hits[:10]]
            header += "\n" + "\n".join(extra_lines)
        await interaction.response.send_message(header, view=view, ephemeral=True)
    else:
        lines = [f"alias `{a}` → `{t}`" for a, t in alias_hits[:25]]
        await interaction.response.send_message(
            "🔎 No direct matches. Aliases:\n" + "\n".join(lines), ephemeral=True
        )


@bot.tree.command(name="stopone", description="Stop a single currently-playing sound by name.")
@app_commands.describe(name="The sound to stop.")
@app_commands.autocomplete(name=sound_name_autocomplete)
async def stopone(interaction: discord.Interaction, name: str):
    guild = interaction.guild
    if guild is None:
        await interaction.response.send_message("This command only works in servers.", ephemeral=True)
        return
    vc = guild.voice_client
    if not vc:
        await interaction.response.send_message("I'm not in a voice channel.", ephemeral=True)
        return
    mixer = getattr(vc, "mixer", None)
    if not isinstance(mixer, AudioMixer):
        await interaction.response.send_message("Nothing is playing.", ephemeral=True)
        return
    canonical = resolve_sound_name(name)
    if not canonical:
        await interaction.response.send_message(f"No sound named `{name}`.", ephemeral=True)
        return
    n = mixer.stop_by_name(canonical)
    if n == 0:
        await interaction.response.send_message(
            f"`{canonical}` isn't currently playing.", ephemeral=True
        )
    else:
        await interaction.response.send_message(
            f"⏹️ Stopped **{n}** instance(s) of `{canonical}`.", ephemeral=True
        )


@bot.tree.command(name="nowplaying", description="Show sounds currently playing in this server's voice channel.")
async def nowplaying(interaction: discord.Interaction):
    guild = interaction.guild
    if guild is None:
        await interaction.response.send_message("This command only works in servers.", ephemeral=True)
        return
    vc = guild.voice_client
    if not vc:
        await interaction.response.send_message("I'm not in a voice channel.", ephemeral=True)
        return
    mixer = getattr(vc, "mixer", None)
    names = mixer.active_names() if isinstance(mixer, AudioMixer) else []
    if not names:
        await interaction.response.send_message("Nothing is playing right now.", ephemeral=True)
        return

    counts: dict[str, int] = {}
    for n in names:
        counts[n] = counts.get(n, 0) + 1
    lines = [f"`{n}`" + (f" ×{c}" if c > 1 else "") for n, c in sorted(counts.items())]
    await interaction.response.send_message("🔊 Now playing:\n" + "\n".join(lines), ephemeral=True)


# =========================
# Favorites
# =========================

class FavoritesView(discord.ui.View):
    """Soundboard view scoped to a user's favorites."""
    def __init__(self, user_id: str, page: int = 0, timeout: float | None = None):
        super().__init__(timeout=timeout)
        self.user_id = user_id
        self.page = page

        names = [s for s in favorites.get(user_id, []) if s in sounds]
        names.sort()
        self.sound_names = names
        self.page_count = max(1, math.ceil(len(names) / PAGE_SIZE))

        start = page * PAGE_SIZE
        for nm in names[start:start + PAGE_SIZE]:
            self.add_item(SoundButton(label=nm, sound_name=nm))

        if self.page_count > 1:
            self.add_item(FavoritesPrevButton())
            self.add_item(FavoritesNextButton())


class FavoritesPrevButton(discord.ui.Button):
    def __init__(self):
        super().__init__(label="◀ Prev", style=discord.ButtonStyle.secondary, row=4)

    async def callback(self, interaction: discord.Interaction):
        view: FavoritesView = self.view  # type: ignore
        new_page = (view.page - 1) % view.page_count
        new_view = FavoritesView(view.user_id, page=new_page, timeout=None)
        await interaction.response.edit_message(
            content=f"⭐ Favorites (page {new_page + 1}/{view.page_count}):", view=new_view
        )


class FavoritesNextButton(discord.ui.Button):
    def __init__(self):
        super().__init__(label="Next ▶", style=discord.ButtonStyle.secondary, row=4)

    async def callback(self, interaction: discord.Interaction):
        view: FavoritesView = self.view  # type: ignore
        new_page = (view.page + 1) % view.page_count
        new_view = FavoritesView(view.user_id, page=new_page, timeout=None)
        await interaction.response.edit_message(
            content=f"⭐ Favorites (page {new_page + 1}/{view.page_count}):", view=new_view
        )


@bot.tree.command(name="favorite", description="Add a sound to your favorites.")
@app_commands.describe(name="Sound name.")
@app_commands.autocomplete(name=sound_name_autocomplete)
async def favorite(interaction: discord.Interaction, name: str):
    canonical = resolve_sound_name(name)
    if not canonical:
        await interaction.response.send_message(f"No sound named `{name}`.", ephemeral=True)
        return
    uid = str(interaction.user.id)
    bucket = favorites.setdefault(uid, [])
    if canonical in bucket:
        await interaction.response.send_message(
            f"`{canonical}` is already in your favorites.", ephemeral=True
        )
        return
    bucket.append(canonical)
    save_favorites(favorites)
    await interaction.response.send_message(
        f"⭐ Added `{canonical}` to your favorites.", ephemeral=True
    )


@bot.tree.command(name="unfavorite", description="Remove a sound from your favorites.")
@app_commands.describe(name="Sound name.")
@app_commands.autocomplete(name=sound_name_autocomplete)
async def unfavorite(interaction: discord.Interaction, name: str):
    canonical = resolve_sound_name(name) or name.strip().lower()
    uid = str(interaction.user.id)
    bucket = favorites.get(uid, [])
    if canonical not in bucket:
        await interaction.response.send_message(
            f"`{canonical}` isn't in your favorites.", ephemeral=True
        )
        return
    bucket.remove(canonical)
    save_favorites(favorites)
    await interaction.response.send_message(
        f"Removed `{canonical}` from your favorites.", ephemeral=True
    )


@bot.tree.command(name="myfavorites", description="Open a soundboard with your favorites.")
async def myfavorites(interaction: discord.Interaction):
    uid = str(interaction.user.id)
    if not favorites.get(uid):
        await interaction.response.send_message(
            "You haven't favorited anything yet. Use `/favorite name:`.", ephemeral=True
        )
        return
    view = FavoritesView(uid, page=0, timeout=None)
    if not view.sound_names:
        await interaction.response.send_message(
            "Your favorites all reference removed sounds. Use `/favorite` again.",
            ephemeral=True,
        )
        return
    await interaction.response.send_message(
        f"⭐ Favorites (page 1/{view.page_count}):", view=view, ephemeral=True
    )


# =========================
# Analytics extensions
# =========================

PERIOD_CHOICES = [
    app_commands.Choice(name="all time", value="all"),
    app_commands.Choice(name="last 24 hours", value="day"),
    app_commands.Choice(name="last 7 days",   value="week"),
    app_commands.Choice(name="last 30 days",  value="month"),
]


def _period_seconds(period: str) -> float:
    return {"day": 86400.0, "week": 7 * 86400.0, "month": 30 * 86400.0}.get(period, 0.0)


@bot.tree.command(name="topsoundsperiod", description="Top sounds within a rolling time window.")
@app_commands.describe(period="Window of time to count plays over.")
@app_commands.choices(period=PERIOD_CHOICES)
async def topsoundsperiod(interaction: discord.Interaction, period: app_commands.Choice[str]):
    secs = _period_seconds(period.value)
    if secs <= 0:
        # All-time: reuse the existing aggregate.
        if not sound_stats:
            await interaction.response.send_message("No plays recorded yet.", ephemeral=False)
            return
        top = sorted(sound_stats.items(), key=lambda kv: kv[1], reverse=True)[:20]
    else:
        events = play_history_in_window(secs)
        if not events:
            await interaction.response.send_message(
                f"No plays in the {period.name}.", ephemeral=False
            )
            return
        counts: dict[str, int] = {}
        for ev in events:
            sn = str(ev.get("sound", ""))
            if sn:
                counts[sn] = counts.get(sn, 0) + 1
        top = sorted(counts.items(), key=lambda kv: kv[1], reverse=True)[:20]

    lines = [f"**{i+1}.** `{n}` — {c}" for i, (n, c) in enumerate(top)]
    await interaction.response.send_message(
        f"🏆 Top sounds — **{period.name}**:\n" + "\n".join(lines), ephemeral=False
    )


@bot.tree.command(name="history", description="Show the last sounds played in this server.")
@app_commands.describe(limit="How many entries (default 20, max 50).")
async def history(interaction: discord.Interaction, limit: Optional[int] = 20):
    guild = interaction.guild
    if guild is None:
        await interaction.response.send_message("This command only works in servers.", ephemeral=True)
        return
    n = max(1, min(50, int(limit or 20)))
    gid = str(guild.id)
    events = [
        ev for ev in read_play_history()
        if ev.get("guild_id") == gid
    ][-n:]

    if not events:
        await interaction.response.send_message("No plays recorded for this server yet.", ephemeral=True)
        return

    lines = []
    for ev in events:
        ts = str(ev.get("ts", ""))
        when = ts.replace("T", " ").replace("+00:00", " UTC") if ts else "?"
        sn = ev.get("sound", "?")
        uid = ev.get("user_id")
        who = f"<@{uid}>" if uid else "(unknown)"
        src = ev.get("source") or "button"
        lines.append(f"`{when}` — {who} → **{sn}** *({src})*")

    await interaction.response.send_message(
        "🕒 Recent plays:\n" + "\n".join(lines), ephemeral=True
    )


@bot.tree.command(name="achievements", description="Show your soundboard achievements.")
async def achievements(interaction: discord.Interaction):
    uid = str(interaction.user.id)
    held = list(achievements_unlocked.get(uid, []))
    if not held:
        await interaction.response.send_message(
            "No achievements yet. Add and play sounds to unlock them.", ephemeral=True
        )
        return
    lines = [f"🏅 **{ACHIEVEMENTS.get(c, c)}**" for c in held]
    await interaction.response.send_message(
        "Your achievements:\n" + "\n".join(lines), ephemeral=True
    )


# =========================
# Soft delete + restore
# =========================

@bot.tree.command(name="restore", description="Restore a sound from the trash.")
@app_commands.describe(name="Sound name to restore.")
async def restore(interaction: discord.Interaction, name: str):
    if not interaction.user.guild_permissions.manage_guild:
        await interaction.response.send_message(
            "You need **Manage Server** to restore sounds.", ephemeral=True
        )
        return
    sn = name.strip().lower()
    info = trash_meta.get(sn)
    if not info:
        await interaction.response.send_message(
            f"`{sn}` is not in the trash.", ephemeral=True
        )
        return
    if sn in sounds:
        await interaction.response.send_message(
            f"`{sn}` already exists. Rename or remove it first.", ephemeral=True
        )
        return

    filename = info.get("filename") or ""
    src = TRASH_DIR / filename
    dest = SOUNDS_DIR / filename
    if not src.exists():
        await interaction.response.send_message(
            "Trashed file is missing — cannot restore.", ephemeral=True
        )
        return
    try:
        src.rename(dest)
    except Exception as e:
        await interaction.response.send_message(f"Restore failed: {e}", ephemeral=True)
        return

    sounds[sn] = filename
    save_sounds(sounds)
    sound_categories.setdefault(sn, info.get("category", "uncategorized"))
    save_sound_categories(sound_categories)

    trash_meta.pop(sn, None)
    save_trash_meta(trash_meta)

    record_audit(
        "restore_sound",
        actor_id=str(interaction.user.id),
        actor_name=getattr(interaction.user, "display_name", str(interaction.user)),
        guild_id=str(interaction.guild.id) if interaction.guild else None,
        sound=sn,
    )
    await interaction.response.send_message(f"✅ Restored `{sn}`.", ephemeral=True)
    await refresh_everything_after_library_change()


@bot.tree.command(name="listtrash", description="List sounds currently in the trash.")
async def listtrash(interaction: discord.Interaction):
    if not trash_meta:
        await interaction.response.send_message("Trash is empty.", ephemeral=True)
        return
    lines = []
    for sn, info in sorted(trash_meta.items()):
        ts = str(info.get("deleted_at", ""))
        when = ts.replace("T", " ").replace("+00:00", " UTC") if ts else "?"
        lines.append(f"`{sn}` — deleted {when}")
    body = "🗑️ **Trash**\n" + "\n".join(lines)
    if len(body) <= 2000:
        await interaction.response.send_message(body, ephemeral=True)
    else:
        buf = io.BytesIO("\n".join(lines).encode("utf-8"))
        await interaction.response.send_message(
            f"Trash (**{len(trash_meta)}** entries) attached:",
            file=discord.File(fp=buf, filename="trash.txt"),
            ephemeral=True,
        )


# =========================
# Help
# =========================

COMMAND_CATEGORIES: dict[str, str] = {
    "join": "🔊 Voice & Playback",
    "leave": "🔊 Voice & Playback",
    "stop": "🔊 Voice & Playback",
    "stopone": "🔊 Voice & Playback",
    "nowplaying": "🔊 Voice & Playback",
    "random": "🔊 Voice & Playback",
    "soundboard": "🔊 Voice & Playback",

    "addsound": "🗂️ Library Management",
    "removesound": "🗂️ Library Management",
    "renamesound": "🗂️ Library Management",
    "replacefile": "🗂️ Library Management",
    "listsounds": "🗂️ Library Management",
    "claim": "🗂️ Library Management",
    "restore": "🗂️ Library Management",
    "listtrash": "🗂️ Library Management",

    "setcategory": "📂 Categories",
    "categories": "📂 Categories",
    "createcategory": "📂 Categories",
    "movecategory": "📂 Categories",

    "addalias": "🔗 Aliases",
    "removealias": "🔗 Aliases",
    "listaliases": "🔗 Aliases",

    "entrysound": "🚪 Entry & Leave Sounds",
    "setentrysound": "🚪 Entry & Leave Sounds",
    "leavesound": "🚪 Entry & Leave Sounds",
    "setleavesound": "🚪 Entry & Leave Sounds",
    "entryleavecooldown": "🚪 Entry & Leave Sounds",

    "favorite": "⭐ Favorites",
    "unfavorite": "⭐ Favorites",
    "myfavorites": "⭐ Favorites",

    "search": "🔎 Discovery",
    "preview": "🔎 Discovery",

    "volume": "🎚️ Volume & Cooldowns",
    "soundvolume": "🎚️ Volume & Cooldowns",
    "soundcooldown": "🎚️ Volume & Cooldowns",
    "usercooldown": "🎚️ Volume & Cooldowns",
    "idletimeout": "🎚️ Volume & Cooldowns",
    "maxduration": "🎚️ Volume & Cooldowns",

    "topsounds": "📊 Analytics",
    "mytopsounds": "📊 Analytics",
    "topsoundsperiod": "📊 Analytics",
    "topadders": "📊 Analytics",
    "recentlyadded": "📊 Analytics",
    "history": "📊 Analytics",
    "achievements": "📊 Analytics",

    "setsoundboardchannel": "⚙️ Server Setup",
    "soundboardsettings": "⚙️ Server Setup",
    "setbackupchannel": "⚙️ Server Setup",
    "backup": "⚙️ Server Setup",

    "exportsounds": "📦 Sharing",
    "importsounds": "📦 Sharing",

    "help": "ℹ️ Info",
    "botinfo": "ℹ️ Info",
}

HELP_CATEGORY_ORDER = [
    "🔊 Voice & Playback",
    "🗂️ Library Management",
    "📂 Categories",
    "🔗 Aliases",
    "🚪 Entry & Leave Sounds",
    "⭐ Favorites",
    "🔎 Discovery",
    "🎚️ Volume & Cooldowns",
    "📊 Analytics",
    "⚙️ Server Setup",
    "📦 Sharing",
    "ℹ️ Info",
]


@bot.tree.command(name="help", description="Show all commands, grouped by category.")
async def help_cmd(interaction: discord.Interaction):
    grouped: dict[str, list[str]] = {}
    for cmd in bot.tree.get_commands():
        if not isinstance(cmd, app_commands.Command):
            continue
        cat = COMMAND_CATEGORIES.get(cmd.name, "Other")
        grouped.setdefault(cat, []).append(f"`/{cmd.name}` — {cmd.description}")

    embed = discord.Embed(
        title="🎛️ Soundboard Commands",
        description="All available slash commands, grouped by what they do.",
        color=discord.Color.blurple(),
    )

    order = [c for c in HELP_CATEGORY_ORDER if c in grouped]
    order += sorted(c for c in grouped if c not in HELP_CATEGORY_ORDER)

    for cat in order:
        value = "\n".join(sorted(grouped[cat]))
        if len(value) > 1024:
            value = value[:1000] + "\n…"
        embed.add_field(name=cat, value=value, inline=False)

    await interaction.response.send_message(embed=embed, ephemeral=True)


@bot.tree.command(name="botinfo", description="Show overall bot and sound library stats.")
async def botinfo(interaction: discord.Interaction):
    uptime_s = max(0.0, time.time() - BOT_START_TIME)
    days, rem = divmod(int(uptime_s), 86400)
    hours, rem = divmod(rem, 3600)
    minutes, _ = divmod(rem, 60)
    uptime_str = f"{days}d {hours}h {minutes}m" if days else f"{hours}h {minutes}m"

    total_plays = sum(sound_stats.values())
    known_cats = set(categories_list) | {c for c in sound_categories.values() if isinstance(c, str) and c}

    embed = discord.Embed(title="🎛️ Soundboard Info", color=discord.Color.blurple())
    embed.add_field(name="Sounds", value=str(len(sounds)), inline=True)
    embed.add_field(name="Categories", value=str(len(known_cats)), inline=True)
    embed.add_field(name="Aliases", value=str(len(aliases)), inline=True)
    embed.add_field(name="Total plays", value=str(total_plays), inline=True)
    embed.add_field(name="Servers", value=str(len(bot.guilds)), inline=True)
    embed.add_field(name="Uptime", value=uptime_str, inline=True)
    await interaction.response.send_message(embed=embed, ephemeral=False)


# =========================
# Idle-disconnect background task
# =========================

@tasks.loop(minutes=1)
async def idle_disconnect_task():
    for guild in bot.guilds:
        try:
            timeout_min = float(idle_timeouts.get(str(guild.id), 0.0))
            if timeout_min <= 0:
                continue
            vc = guild.voice_client
            if not vc:
                continue
            idle = voice_idle_seconds(guild.id)
            if idle >= timeout_min * 60.0:
                try:
                    await vc.disconnect()
                    log.info(
                        "Auto-disconnected from voice in guild %s after %.1f min idle",
                        guild.id, idle / 60.0,
                    )
                except Exception as e:
                    log.warning("Auto-disconnect failed in guild %s: %s", guild.id, e)
        except Exception as e:
            log.debug("idle_disconnect_task guild loop error: %s", e)


@idle_disconnect_task.before_loop
async def _before_idle_disconnect():
    await bot.wait_until_ready()


# =========================
# Debounced stats flush
# =========================

@tasks.loop(seconds=30)
async def stats_flush_task():
    try:
        await asyncio.to_thread(flush_stats_if_dirty)
    except Exception as e:
        log.warning("Stats flush failed: %s", e)


@stats_flush_task.before_loop
async def _before_stats_flush():
    await bot.wait_until_ready()


@bot.tree.command(name="idletimeout", description="Auto-disconnect from voice after N minutes idle (0 disables).")
@app_commands.describe(minutes="Minutes of no playback before auto-disconnect.")
async def idletimeout(interaction: discord.Interaction, minutes: float):
    guild = interaction.guild
    if guild is None:
        await interaction.response.send_message("This command only works in servers.", ephemeral=True)
        return
    if not interaction.user.guild_permissions.manage_guild:
        await interaction.response.send_message(
            "You need **Manage Server** to change this.", ephemeral=True
        )
        return
    m = max(0.0, float(minutes))
    if m == 0:
        idle_timeouts.pop(str(guild.id), None)
    else:
        idle_timeouts[str(guild.id)] = m
    save_idle_timeouts(idle_timeouts)
    msg = "✅ Idle disconnect disabled." if m == 0 else f"✅ Idle disconnect set to **{m:.1f}** min."
    await interaction.response.send_message(msg, ephemeral=True)


@bot.tree.command(
    name="maxduration",
    description="Show or set the max length (seconds) allowed for new sounds. 0 disables the cap."
)
@app_commands.describe(seconds="New max length in seconds. Leave empty to view. 0 disables the cap.")
async def maxduration(interaction: discord.Interaction, seconds: Optional[float] = None):
    guild = interaction.guild
    if guild is None:
        await interaction.response.send_message("This command only works in servers.", ephemeral=True)
        return

    if seconds is None:
        cap = max_duration_for_guild(guild.id)
        msg = (
            "No length limit on new sounds."
            if cap <= 0
            else f"New sounds must be **{cap:.0f}s** or shorter."
        )
        await interaction.response.send_message(msg, ephemeral=True)
        return

    if not interaction.user.guild_permissions.manage_guild:
        await interaction.response.send_message(
            "You need **Manage Server** to change this.", ephemeral=True
        )
        return

    s = max(0.0, float(seconds))
    if s == 0:
        max_durations[str(guild.id)] = 0.0
        msg = "✅ Sound length limit disabled — sounds of any length are allowed."
    else:
        max_durations[str(guild.id)] = s
        msg = f"✅ New sounds must now be **{s:.0f}s** or shorter."
    save_max_durations(max_durations)
    await interaction.response.send_message(msg, ephemeral=True)


# =========================
# Main
# =========================

if __name__ == "__main__":
    if not TOKEN:
        raise RuntimeError("DISCORD_BOT_TOKEN environment variable not set.")
    try:
        bot.run(TOKEN)
    finally:
        # Stats are flushed every 30s by stats_flush_task, but persist
        # anything still pending so a clean shutdown never loses counts.
        flush_stats_if_dirty()
