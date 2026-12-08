"""Reading memory: what has been read here before.

engawa is single-user, so there is one record file: CACHE_DIR/reads.json
(at most 2000 records, kept 180 days, oldest dropped first). On by default;
ENGAWA_REMEMBER_READS=0 turns it off — then nothing is written, nothing is
marked, and daily_poem / daily_art stop skipping what was already seen.

Record kinds (one file, so one cap and one place to look):

    article  web_read from the start   key article:<normalized url>  {url, final_url, title, site, date}
    poem     daily_poem                key poem:<sentence>           {sentence, author, title, date}
    art      daily_art                 key art:<artwork id>          {id, title, page_url, date}
    apod     apod                      key apod:<APOD date>          {date, title, page_url}

`date` is the local calendar day of the reading. Re-reading the same thing
refreshes its record. Look-back windows (60 days for poems, 90 for keyword
artworks) are applied at query time on the write timestamp.

Everything here is best-effort: a store failure is logged and treated as "no
record", never surfaced as a tool failure.
"""
from __future__ import annotations

import asyncio
import logging
from datetime import date as date_cls
from datetime import datetime
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urlparse, urlsplit, urlunsplit

from . import config
from .store import CappedStore

log = logging.getLogger("engawa.reads")

MAX_ITEMS = 2000
MAX_AGE_DAYS = 180

_stores: dict[str, CappedStore] = {}


def store() -> CappedStore | None:
    """The reading-memory store, or None when ENGAWA_REMEMBER_READS is off."""
    if not config.REMEMBER_READS:
        return None
    path: Path = config.CACHE_DIR / "reads.json"
    st = _stores.get(str(path))
    if st is None:
        st = _stores[str(path)] = CappedStore(path, MAX_ITEMS, MAX_AGE_DAYS)
    return st


def today() -> date_cls:
    return datetime.now(config.local_tz()).date()


def norm_url(u: str) -> str:
    """Normalization for "same page?" checks: lowercase scheme/host, default
    port dropped, fragment dropped, utm_* parameters dropped, trailing slash
    dropped. Anything unparsable comes back stripped of whitespace."""
    raw = (u or "").strip()
    try:
        x = urlsplit(raw)
        scheme = x.scheme.lower()
        if scheme not in ("http", "https") or not x.hostname:
            return raw
        host = x.hostname.lower()
        if ":" in host:                      # IPv6 literal keeps its brackets
            host = f"[{host}]"
        port = x.port
        if port and not ((scheme == "http" and port == 80) or (scheme == "https" and port == 443)):
            host = f"{host}:{port}"
        query = urlencode([(k, v) for k, v in parse_qsl(x.query, keep_blank_values=True)
                           if not k.lower().startswith("utm_")])
        return urlunsplit((scheme, host, x.path.rstrip("/"), query, ""))
    except ValueError:
        return raw


def _site(u: str) -> str:
    try:
        host = (urlparse(u).hostname or "").lower()
    except ValueError:
        return ""
    return host[4:] if host.startswith("www.") else host


def article_key(u: str) -> str:
    return "article:" + norm_url(u)


def snapshot(st: CappedStore | None) -> dict[str, dict]:
    """All live records as a dict (read the file once per tool call)."""
    if st is None:
        return {}
    try:
        return dict(st.items())
    except Exception as e:  # noqa: BLE001 — side record; never fail the tool
        log.warning("reading memory unreadable (treated as empty): %s", type(e).__name__)
        return {}


def read_before(records: dict[str, dict], urls: list[str]) -> str:
    """"MM-DD" of the latest earlier-day read of any of these URLs; "" when
    never read, or read only today (a same-day re-read is not news)."""
    best = None
    for u in urls:
        if not u:
            continue
        rec = records.get(article_key(u))
        if not rec:
            continue
        try:
            d = date_cls.fromisoformat(str(rec.get("date", "")))
        except ValueError:
            continue
        if best is None or d > best:
            best = d
    return best.strftime("%m-%d") if best is not None and best < today() else ""


def put(st: CappedStore | None, key: str, value: dict) -> None:
    """Record one thing (any kind). Failures are logged, never raised."""
    if st is None or not key:
        return
    try:
        st.put(key, value)
    except Exception as e:  # noqa: BLE001 — side record; never fail the tool
        log.warning("reading memory write failed (tool result unaffected): %s", type(e).__name__)


def record_article(st: CappedStore | None, url: str, final_url: str, title: str) -> None:
    """One read, two keys: the requested address and the final one after
    redirects (one key when they normalize the same), so a feed entry whose
    link redirects still matches."""
    value = {"kind": "article", "url": url, "final_url": final_url or "",
             "title": (title or "")[:200], "site": _site(final_url or url),
             "date": today().isoformat()}
    for k in {article_key(url)} | ({article_key(final_url)} if final_url else set()):
        put(st, k, value)


def recent_keys(st: CappedStore | None, prefix: str, days: int) -> set[str]:
    """Keys under `prefix` (e.g. "art:") written within `days` days, prefix
    stripped — the identity is the key itself, not a field of the value."""
    if st is None:
        return set()
    try:
        return {k[len(prefix):] for k, _v in st.recent(days) if k.startswith(prefix)}
    except Exception as e:  # noqa: BLE001
        log.warning("reading memory unreadable (treated as empty): %s", type(e).__name__)
        return set()


# Async tools call these: a write may wait (briefly) for another process's
# file lock, which must not block the event loop.

async def aput(st: CappedStore | None, key: str, value: dict) -> None:
    if st is not None and key:
        await asyncio.to_thread(put, st, key, value)


async def arecord_article(st: CappedStore | None, url: str, final_url: str, title: str) -> None:
    if st is not None:
        await asyncio.to_thread(record_article, st, url, final_url, title)
