"""Runtime configuration, all overridable via environment variables.

Everything engawa writes to disk lives under CACHE_DIR: a poem-API token, the
user layer of the feed shelf, the hobby list, a 30-day cache of NASA's
picture of the day, install_seed (one random number giving this install its
own daily order; see store.install_seed), and — unless
ENGAWA_REMEMBER_READS=0 — the reading memory (reads.json: what was read,
drawn or seen here, so it can be marked as read before; see reads.py).
"""
from __future__ import annotations

import os
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path

HOST = os.getenv("ENGAWA_HOST", "127.0.0.1")
PORT = int(os.getenv("ENGAWA_PORT", "8799"))

# Observer location for sky_tonight. Defaults to the Royal Observatory,
# Greenwich — set your own coordinates to get meaningful rise/set times.
LAT = float(os.getenv("ENGAWA_LAT", "51.4769"))
LON = float(os.getenv("ENGAWA_LON", "-0.0005"))

# NASA APOD works out of the box with DEMO_KEY (rate-limited to ~50 req/day).
# Get a free personal key at https://api.nasa.gov if you need more.
NASA_API_KEY = os.getenv("NASA_API_KEY", "DEMO_KEY")

# Escape hatch for people who *want* to read feeds on their own LAN.
# Off by default: with it off, engawa refuses to fetch anything that does not
# resolve to a public unicast address (SSRF guard).
ALLOW_PRIVATE_URLS = os.getenv("ENGAWA_ALLOW_PRIVATE_URLS", "") == "1"

# Language for hobby_corner news (Bing News `setlang`, e.g. "zh-hans", "ja",
# "en"). Empty = let Bing pick from the caller's IP. Anything that is not a
# plain language tag is ignored rather than forwarded.
_NEWS_LANG_RAW = os.getenv("ENGAWA_NEWS_LANG", "").strip()
NEWS_LANG = (_NEWS_LANG_RAW
             if re.fullmatch(r"[A-Za-z]{2,3}(-[A-Za-z0-9]{2,8})*", _NEWS_LANG_RAW)
             else "")


# Reading memory (reads.json): web_read / rss_read mark what was read before,
# daily_poem and daily_art skip what was already seen. On by default; set
# ENGAWA_REMEMBER_READS=0 (or false/no/off) to keep nothing — then nothing is
# written and nothing is marked.
def remember_reads_from_env(raw: str | None) -> bool:
    """ENGAWA_REMEMBER_READS -> on/off. Unset or empty = on; 0/false/no/off
    (any case, surrounding spaces ignored) = off; anything else = on."""
    return (raw or "").strip().lower() not in ("0", "false", "no", "off")


REMEMBER_READS = remember_reads_from_env(os.getenv("ENGAWA_REMEMBER_READS"))


def _default_cache_dir() -> Path:
    xdg = os.getenv("XDG_CACHE_HOME")
    base = Path(xdg) if xdg else Path.home() / ".cache"
    return base / "engawa-mcp"


CACHE_DIR = Path(os.getenv("ENGAWA_CACHE_DIR", str(_default_cache_dir())))


def local_tz() -> timezone:
    """Timezone used for sky_tonight and "today" semantics.

    ENGAWA_TZ_OFFSET (hours, e.g. "9" or "-5.5") wins if set; otherwise the
    system's local timezone.
    """
    raw = os.getenv("ENGAWA_TZ_OFFSET", "")
    if raw:
        return timezone(timedelta(hours=float(raw)))
    tz = datetime.now().astimezone().tzinfo
    if isinstance(tz, timezone):
        return tz
    # Non-fixed tzinfo (zoneinfo etc.) — freeze the current UTC offset, which
    # is all the almanac formatting needs.
    offset = datetime.now().astimezone().utcoffset() or timedelta(0)
    return timezone(offset)
