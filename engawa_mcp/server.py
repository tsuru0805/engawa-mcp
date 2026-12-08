"""engawa (縁側) — the porch of the house, the side that faces the world.

Your agent has tools for work. This is a porch for it to sit on: read a page
or a feed, check tonight's moon, look at one painting a day. Every upstream
is free and loginless; the only state on disk is a small cache dir, including
a local reading memory that marks what was read before (ENGAWA_REMEMBER_READS=0
turns it off). See README.

Tools (15):
    web_read, rss_read,
    shelf, shelf_add, shelf_suggest, shelf_remove,
    sky_tonight, apod, daily_art, arxiv_new, daily_poem, on_this_day,
    hobby_corner, hobby_add, hobby_remove
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import random
import re
from datetime import date as date_cls
from datetime import datetime, timedelta

import feedparser
import httpx
from bs4 import BeautifulSoup
from mcp.server import MCPServer

from . import config, feeds, fetching, hobby, net, reads, shelf, sky
from .feeds import err as _err
from .store import CappedStore, install_seed

from . import __version__

log = logging.getLogger("engawa")

mcp = MCPServer(
    name="engawa",
    version=__version__,
    instructions=("engawa: a porch for looking at the world — web pages, RSS, "
                  "a curated feed shelf, a hobby corner (news on topics the "
                  "user picked), tonight's sky, and a few daily delights. "
                  "Public information only, no logins."),
)

# Concurrent web_read calls run freely; only the browser-render fallback is
# capped (fetching.DYNAMIC_CONCURRENCY Chromiums at once).
_poem_token_lock = asyncio.Lock()


# ─── 1. web_read ─────────────────────────────────────────────────

@mcp.tool()
async def web_read(url: str, offset: int = 0, length: int = 3000) -> dict:
    """Read any web page: give a URL, get title + clean article text + links.

    Two lanes inside: httpx + readability for static pages (fast), and an
    automatic fallback to a real browser render for SPAs (needs the optional
    `engawa-mcp[browser]` extra). Long articles: page through with `offset`,
    watching `total_length` (the text is kept for 10 minutes, so paging does
    not re-fetch).

    Boundaries:
    - No login state. To "click" a link, call web_read again with that
      link's URL.
    - Login-walled platforms (x.com etc.) won't yield anything useful.
    - Pages you read are remembered locally (address, title, day) to mark
      them as read before; the user can turn this off.

    Args:
        url: full URL (http:// or https://)
        offset: character offset into the article text (for paging)
        length: max characters returned this call (default 3000)

    Returns:
        {ok, title, content, total_length, links (≤10), note, read_before?}
        read_before = "MM-DD", present only when this page was read on an
        earlier day. ok=false with text = the site answered with an error
        page (note says which).
    """
    def _fail(note: str) -> dict:
        return {"ok": False, "title": "", "content": "", "total_length": 0,
                "links": [], "note": note}

    if re.match(r"https?://(www\.|mobile\.)?(twitter\.com|x\.com)/", url or "", re.I):
        return _fail("x.com sits behind a login wall; engawa reads the open web only")
    guard = await net.url_public_ok(url)
    if guard:
        return _fail(guard)
    offset = max(0, int(offset))
    length = max(200, min(int(length), 20000))
    page = await fetching.open_page(url, offset=offset, length=length)
    if page["total_length"] == 0 and not page["content"]:
        return _fail(page["note"] or "nothing readable at that URL")
    out = {
        "ok": page["ok"],
        "title": page["title"],
        "content": page["content"],
        "total_length": page["total_length"],
        "links": page["links"][:10],
        "note": page["note"],
    }
    st = reads.store()
    if st is not None:
        before = reads.read_before(reads.snapshot(st), [url, page.get("final_url", "")])
        if before:
            out["read_before"] = before
        if offset == 0 and page["ok"]:   # a read from the start counts once; paging does not
            await reads.arecord_article(st, url, page.get("final_url", ""), page["title"])
    return out


# ─── 2. the shelf ────────────────────────────────────────────────

@mcp.tool(name="shelf")
async def shelf_list(tag: str = "") -> dict:
    """The engawa shelf: curated feed sources (name / one-liner / tags).
    Feed a name straight into rss_read.

    Two layers: built-in picks that ship with the package, plus whatever you
    add with shelf_add.

    Args:
        tag: filter to one shelf tag — science / ocean / longform /
             architecture / wonder / hobby. Empty = everything.

    Returns:
        {ok, tags, entries: [{name, title, url, tags, note, picked_by, source}], note}
    """
    tag = (tag or "").strip().lower()
    if tag and tag not in shelf.TAGS:
        return _err(f"unknown tag; choose from: {', '.join(shelf.TAGS)}",
                    tags=list(shelf.TAGS), entries=[])
    merged, merr = shelf.merged()
    entries = [shelf.entry_view(n, e) for n, e in merged.items()
               if not tag or tag in e.get("tags", [])]
    note = "call rss_read(feed_url=name) to read one" if entries else "this tag is still empty"
    if merr:
        note = f"⚠ {merr}. " + note
    return {"ok": True, "tags": list(shelf.TAGS), "entries": entries, "note": note}


@mcp.tool()
async def shelf_add(url: str, name: str = "", note: str = "", tags: str = "",
                    picked_by: str = "") -> dict:
    """Add a source to the shelf. Give any site address — if it is already a
    feed it is used as-is; otherwise its RSS/Atom feed is discovered
    (page-declared <link> first, common paths as fallback) and verified with
    a real fetch before anything is saved.

    Args:
        url: full http(s) address of a site or feed (e.g. https://nautil.us)
        name: shelf name (optional; lowercase letters/digits/hyphens, 2-40
              chars; empty = derived from the domain, collisions get -2)
        note: one-line description (optional)
        tags: comma-separated, from science/ocean/longform/architecture/wonder/hobby
              (hobby = also shown in hobby_corner)
        picked_by: free-form provenance — who asked for this source (optional)

    Returns:
        {ok, name, feed_title, feed_url, note}
    """
    name = (name or "").strip().lower()
    if name and not shelf.NAME_RE.match(name):
        return _err("name must be lowercase letters/digits/hyphens, 2-40 chars",
                    name=name, feed_title="", feed_url="")
    if name and name in shelf.BUILTIN:
        return _err(f"'{name}' is a built-in shelf name; pick another",
                    name=name, feed_title="", feed_url="")
    tag_list = [t.strip().lower() for t in (tags or "").split(",") if t.strip()]
    bad = [t for t in tag_list if t not in shelf.TAGS]
    if bad:
        return _err(f"unknown tags {bad}; choose from: {', '.join(shelf.TAGS)}",
                    name=name, feed_title="", feed_url="")
    url = (url or "").strip()
    if url and not re.match(r"^https?://", url, re.I):
        url = "https://" + url          # accept bare "nautil.us" too
    host = (httpx.URL(url).host or "") if re.match(r"^https?://", url, re.I) else ""
    if not host or ("." not in host and host != "localhost"):
        # A dotless "host" is almost always a shelf name passed by mistake.
        return _err("url must be a full site address (like https://nautil.us), "
                    "not a shelf name", name=name, feed_title="", feed_url="")
    feed_url, probe, derr = await shelf.discover_feed(url)
    if not feed_url or probe is None:
        return _err(f"not added: {derr}", name=name, feed_title="", feed_url="")
    try:
        async with shelf.transaction("shelf", shelf.lock):
            user, lerr = shelf.user_load()
            if lerr:  # refuse writes while the file is unhealthy — saving would drop records
                return _err(f"not added: {lerr}", name=name, feed_title="", feed_url=feed_url)
            # Same-feed dedup regardless of layer or whether a name was given.
            nf = shelf.norm_feed_url(feed_url)
            hit_builtin = next((k for k, v in shelf.BUILTIN.items()
                                if shelf.norm_feed_url(v["url"]) == nf), None)
            if hit_builtin:
                return _err(f"already on the built-in shelf as '{hit_builtin}'",
                            name=hit_builtin, feed_title=probe.get("feed_title", ""),
                            feed_url=feed_url)
            same_user = next((k for k, v in user.items()
                              if shelf.norm_feed_url(v.get("url", "")) == nf), None)
            if same_user and name and name != same_user:
                return _err(f"already on the shelf as '{same_user}'; use that name to update",
                            name=same_user, feed_title=probe.get("feed_title", ""),
                            feed_url=feed_url)
            if not name:
                # Derive from the address the caller gave, not the feed host — a
                # site served through FeedBurner should not be named "feedburner".
                name = same_user or shelf.auto_name(url, set(user) | set(shelf.BUILTIN))
            existed = name in user
            user[name] = {"title": probe.get("feed_title") or name, "url": feed_url,
                          "tags": tag_list, "note": (note or "")[:200],
                          "picked_by": re.sub(r"\s+", " ", str(picked_by or "")).strip()[:shelf.PICKED_BY_MAX]}
            try:
                shelf.user_save(user)
            except OSError as e:
                return _err(f"couldn't write the shelf ({type(e).__name__}) — "
                            "check ENGAWA_CACHE_DIR is writable",
                            name=name, feed_title="", feed_url=feed_url)
    except shelf.WriteBlocked as e:
        return _err(f"not added: {e}", name=name, feed_title="", feed_url=feed_url)
    return {"ok": True, "name": name, "feed_title": probe.get("feed_title", ""),
            "feed_url": feed_url, "note": "updated" if existed else "added"}


@mcp.tool()
async def shelf_suggest(tag: str = "") -> dict:
    """A second ring of verified sources that are not on the default shelf.
    Like any of them? shelf_add(url=its url, name=its name).

    Args:
        tag: filter to one shelf tag, empty = everything

    Returns:
        {ok, tags, entries: [{name, title, url, tags, note, on_shelf}], note}
        on_shelf=True means it is already on your shelf (same name or url).
    """
    tag = (tag or "").strip().lower()
    if tag and tag not in shelf.TAGS:
        return _err(f"unknown tag; choose from: {', '.join(shelf.TAGS)}",
                    tags=list(shelf.TAGS), entries=[])
    merged, _merr = shelf.merged()
    on_names = set(merged)
    on_urls = {shelf.norm_feed_url(e.get("url") or "") for e in merged.values()}
    entries = []
    for n, e in shelf.SUGGEST.items():
        if tag and tag not in e["tags"]:
            continue
        entries.append({"name": n, "title": e["title"], "url": e["url"],
                        "tags": list(e["tags"]), "note": e["note"],
                        "on_shelf": (n in on_names
                                     or shelf.norm_feed_url(e["url"]) in on_urls)})
    return {"ok": True, "tags": list(shelf.TAGS), "entries": entries,
            "note": ("like one? shelf_add(url=its url, name=its name)"
                     if entries else "no suggestions under this tag")}


@mcp.tool()
async def shelf_remove(name: str) -> dict:
    """Remove a user-added source from the shelf (built-ins cannot be removed).

    Args:
        name: shelf name

    Returns:
        {ok, name, note}
    """
    name = (name or "").strip().lower()
    try:
        async with shelf.transaction("shelf", shelf.lock):
            user, lerr = shelf.user_load()
            if lerr:  # same rule as shelf_add: no writes while the file is unhealthy
                return _err(f"not removed: {lerr}", name=name)
            if name in user:  # user layer first: shadowed hand-edited records stay removable
                del user[name]
                try:
                    shelf.user_save(user)
                except OSError as e:
                    return _err(f"couldn't write the shelf ({type(e).__name__}) — "
                                "check ENGAWA_CACHE_DIR is writable", name=name)
                return {"ok": True, "name": name, "note": "removed"}
    except shelf.WriteBlocked as e:
        return _err(f"not removed: {e}", name=name)
    if name in shelf.BUILTIN:
        return _err(f"'{name}' is built-in and cannot be removed", name=name)
    return _err(f"nothing on the shelf named '{name}'", name=name)


# ─── 3. rss_read ─────────────────────────────────────────────────

@mcp.tool()
async def rss_read(feed_url: str, limit: int = 10) -> dict:
    """Read any RSS/Atom feed: latest entries as a list.

    The discovery half of a browse loop: spot an interesting entry, then
    web_read its link for the full text. Also accepts shelf names (see the
    shelf tool), e.g. rss_read("aeon"). Entries whose link you already read
    with web_read on an earlier day carry read_before (pages you read are
    remembered locally; the user can turn this off). Entry order is the
    feed's own.

    Args:
        feed_url: full feed URL, or a shelf name
        limit: max entries returned (default 10)

    Returns:
        {ok, feed_title, entries: [{title, link, published, summary, read_before?}], note}
    """
    feed_url, rerr = shelf.resolve(feed_url)
    if rerr:
        return _err(rerr, feed_title="", entries=[])
    out = await feeds.read_feed(feed_url, limit=limit)
    _mark_read_before(out.get("entries", []) if out.get("ok") else [], "link")
    return out


def _mark_read_before(items: list[dict], url_field: str) -> None:
    """Add read_before to list items whose link was read on an earlier day.
    No reading memory (turned off) = items untouched."""
    st = reads.store()
    if st is None or not items:
        return
    records = reads.snapshot(st)
    if not records:
        return
    for it in items:
        before = reads.read_before(records, [it.get(url_field, "")])
        if before:
            it["read_before"] = before


# ─── 4. sky_tonight ──────────────────────────────────────────────

@mcp.tool()
async def sky_tonight(date: str = "", lat: float | None = None,
                      lon: float | None = None) -> dict:
    """Tonight's sky: moon phase, illumination, moonrise/set, sunset, next
    full/new moon, and which naked-eye planets are up at 21:00.

    Computed locally — the one tool here that never touches the network.
    Location defaults to ENGAWA_LAT / ENGAWA_LON; pass lat and lon together
    for somewhere else. Clock times are in the server's timezone (named in
    the receipt), whatever the coordinates.

    Args:
        date: "YYYY-MM-DD"; empty = today (local timezone)
        lat: latitude, -90..90 (optional; give together with lon)
        lon: longitude, -180..180 (optional)

    Returns:
        {ok, date, location, timezone, moon_phase, moon_illumination,
         moonrise, moonset, sunset, next_full_moon, next_new_moon, planets_2100}
        location = "lat,lon" used (marked "(default)" for the configured one);
        timezone = the zone the clock times are in, e.g. "UTC+09:00"
    """
    try:
        day = (date_cls.fromisoformat(date) if date
               else datetime.now(config.local_tz()).date())
    except ValueError:
        return _err(f"date must be YYYY-MM-DD, got: {date!r}")
    if (lat is None) != (lon is None):
        return _err("give lat and lon together (or neither, for the configured location)")
    if lat is not None:
        try:
            lat, lon = float(lat), float(lon)
        except (TypeError, ValueError):
            return _err(f"lat/lon must be numbers, got: {lat!r}, {lon!r}")
        # NaN fails every comparison, so it lands here too.
        if not (-90.0 <= lat <= 90.0 and -180.0 <= lon <= 180.0):
            return _err(f"lat/lon out of range: {lat}, {lon}")
    return {"ok": True, **sky.compute(day, lat, lon)}


# ─── 5. apod ─────────────────────────────────────────────────────
# The classic endpoint (api.nasa.gov/planetary/apod) has been flaky since
# APOD's main site moved to science.nasa.gov in late Sept 2026: mostly
# 503/500, and the odd success is the section landing page titled
# "NASA Science" rather than the day's picture. The fallback is NASA
# Science's public WordPress REST API: one `image-article` post per day, slug
# "apod-YYYY-<month>-<day>-…" (verified 2026-12-08 for today, yesterday,
# 30 days back, 2015 and 2024). The classic endpoint is still tried first and
# used when it returns a real title. Results are cached per APOD date for 30
# days; when both sources are down, the newest cached picture is returned and
# labeled stale. A date the new site simply doesn't have (not published yet,
# out of range) is reported as such — never substituted with another day.

_APOD_API = "https://api.nasa.gov/planetary/apod"
_APOD_WP = "https://science.nasa.gov/wp-json/wp/v2/image-article"
_APOD_WP_FIELDS = "date,slug,link,title,content"
_APOD_MONTHS = ("january", "february", "march", "april", "may", "june", "july",
                "august", "september", "october", "november", "december")
_APOD_SLUG_RE = re.compile(r"^apod-(\d{4})-([a-z]+)-(\d{1,2})-")
_APOD_TITLE_PREFIX_RE = re.compile(r"^APOD:\s*\d{4}\s+[A-Za-z]+\s+\d{1,2}\s*[–—:-]\s*")
# Where the explanation is: cut by page structure, not by phrases. On
# science.nasa.gov it sits in <p class="…media-detail-hero__description">,
# opening with <strong>Explanation:</strong> and closing, inside the same
# <p>, with a <strong>Tomorrow:</strong> (or "Tomorrow’s Picture:") teaser;
# the date line and credits are separate paragraphs. So: take the <p> that
# holds the Explanation <strong>, stop at the next <strong> starting with
# "Tomorrow". An earlier case-insensitive phrase regex cut real prose ("…an
# update December 7, 2026", "…before dawn tomorrow: Venus", "Data credit &
# copyright"). Only when that structure is missing does a plain-text fallback
# run, and its stop phrases are case-sensitive and must start a word.
_APOD_EXPL_TEXT_STOP_RE = re.compile(
    r"(?<![\w’'])(?:Tomorrow[’']s Picture:|Tomorrow:|Follow APOD:|Credit & Copyright|"
    r"Authors & editors|Date:? (?:" + "|".join(m.title() for m in _APOD_MONTHS)
    + r") \d{1,2}, \d{4}\b)")
_APOD_EXPL_IN_P_STOP_RE = re.compile(r"(?<![\w’'])Follow APOD:")
_BLOCK_TAGS = {"p", "div", "br", "li", "ul", "ol", "h1", "h2", "h3", "h4", "h5", "h6",
               "figure", "figcaption", "section", "article", "blockquote", "table", "tr",
               "td", "th", "header", "footer"}
_APOD_FIELDS = ("title", "date", "explanation", "url", "hdurl", "media_type",
                "page_url", "source")
_APOD_KEEP_DAYS = 30
_APOD_MAX_ITEMS = 60
_APOD_EXPL_MAX = 1200


def _html_text(node) -> str:
    """Node -> plain text with no space added at inline-tag boundaries (a, b,
    em…); only block tags and <br> break words. get_text(" ") puts a space at
    every tag edge: "NASA ‘s", "universe -calibrating", "supernovas ."."""
    from bs4 import NavigableString, Tag
    out: list[str] = []

    def walk(n):
        for c in n.children:
            if isinstance(c, NavigableString):
                if type(c).__name__ in ("Comment", "Doctype", "Declaration",
                                        "ProcessingInstruction"):
                    continue
                out.append(str(c))
            elif isinstance(c, Tag):
                if c.name in ("script", "style"):
                    continue
                block = c.name in _BLOCK_TAGS
                if block:
                    out.append(" ")
                walk(c)
                if block:
                    out.append(" ")
    walk(node)
    return re.sub(r"\s+", " ", "".join(out)).strip()


def _apod_explanation(soup) -> str:
    """The explanation text (untrimmed): page structure first, plain-text
    fallback when the structure isn't there."""
    from bs4 import NavigableString, Tag
    for strong in soup.find_all("strong"):
        if not strong.get_text("").strip().startswith("Explanation"):
            continue
        if strong.find_parent("p") is None:
            continue
        parts: list[str] = []
        node = strong.next_sibling
        while node is not None:
            if (isinstance(node, Tag) and node.name == "strong"
                    and node.get_text("").strip().startswith("Tomorrow")):
                break
            if isinstance(node, NavigableString):
                parts.append(str(node))
            elif isinstance(node, Tag):
                parts.append(" " if node.name in _BLOCK_TAGS else "")
                parts.append(_html_text(node))
            node = node.next_sibling
        text = re.sub(r"\s+", " ", "".join(parts)).strip()
        m = _APOD_EXPL_IN_P_STOP_RE.search(text)
        return (text[:m.start()] if m else text).strip()
    text = _html_text(soup)
    i = text.find("Explanation:")
    if i < 0:
        return ""
    expl = text[i + len("Explanation:"):]
    m = _APOD_EXPL_TEXT_STOP_RE.search(expl)
    return (expl[:m.start()] if m else expl).strip()


def _apod_store() -> CappedStore:
    return CappedStore(config.CACHE_DIR / "apod_cache.json", _APOD_MAX_ITEMS, _APOD_KEEP_DAYS)


async def _apod_http(url: str, params, timeout: float) -> httpx.Response:
    """One GET to a fixed NASA host (test seam)."""
    async with httpx.AsyncClient(timeout=timeout, follow_redirects=True) as client:
        return await client.get(url, params=params, headers=net.UA)


def _nasa_reason(resp: httpx.Response) -> str:
    """The reason NASA gives with a 4xx: api.data.gov's gateway shape
    {error: {code, message}}, APOD's own {code, msg}, WordPress's
    {code, message}. "" when there is none."""
    try:
        body = resp.json()
    except Exception:  # noqa: BLE001
        return ""
    if not isinstance(body, dict):
        return ""
    err = body.get("error")
    if isinstance(err, dict):
        return str(err.get("message") or err.get("code") or "")[:200]
    return str(body.get("msg") or body.get("message") or "")[:200]


def _http_fail(resp: httpx.Response) -> str:
    reason = _nasa_reason(resp) if 400 <= resp.status_code < 500 else ""
    return f"HTTP {resp.status_code}" + (f" ({reason})" if reason else "")


async def _apod_old(date: str) -> tuple[dict | None, str]:
    """The classic endpoint, tried once (the fallback covers retries).
    Returns (record, why_not)."""
    params = {"api_key": config.NASA_API_KEY}
    if date:
        params["date"] = date
    try:
        resp = await _apod_http(_APOD_API, params, 20.0)
    except httpx.TimeoutException:
        return None, "timeout"
    except Exception as e:  # noqa: BLE001
        return None, type(e).__name__
    if resp.status_code != 200:
        return None, _http_fail(resp)
    try:
        data = resp.json()
    except Exception:  # noqa: BLE001
        data = None
    if not isinstance(data, dict):
        return None, "unexpected JSON shape"
    title = str(data.get("title") or "").strip()
    if not title or title == "NASA Science":
        return None, f"title was {title or 'empty'!r}, not the day's picture"
    return {
        "title": title,
        "date": str(data.get("date") or date),
        "explanation": str(data.get("explanation") or "")[:_APOD_EXPL_MAX],
        "url": data.get("url", "") or "",
        "hdurl": data.get("hdurl", "") or "",
        "media_type": data.get("media_type", "") or "",
        "page_url": "",
        "source": "api.nasa.gov",
    }, ""


def _apod_slug_date(slug: str) -> date_cls | None:
    m = _APOD_SLUG_RE.match(slug or "")
    if not m or m.group(2) not in _APOD_MONTHS:
        return None
    try:
        return date_cls(int(m.group(1)), _APOD_MONTHS.index(m.group(2)) + 1, int(m.group(3)))
    except ValueError:
        return None


def _apod_parse_post(post: dict) -> dict | None:
    """One NASA Science image-article -> record; None when the structure
    doesn't match (no title, no explanation, or neither image nor video)."""
    day = _apod_slug_date(str(post.get("slug") or ""))
    if day is None:
        return None
    raw_title = post["title"].get("rendered", "") if isinstance(post.get("title"), dict) else ""
    title = _APOD_TITLE_PREFIX_RE.sub("", net.strip_html(raw_title, 300)).strip()
    content = post["content"].get("rendered", "") if isinstance(post.get("content"), dict) else ""
    soup = BeautifulSoup(content or "", "html.parser")
    hdurl = next((a["href"] for a in soup.find_all("a", href=True)
                  if "/cds/apod/" in a["href"]
                  and re.search(r"\.(jpe?g|png|gif|webp|tiff?)$", a["href"], re.I)), "")
    url = next((i["src"] for i in soup.find_all("img", src=True) if "/cds/apod/" in i["src"]), "")
    video = next((f.get("src") for f in soup.find_all(["iframe", "video", "source"])
                  if f.get("src")), "")
    expl = _apod_explanation(soup)
    media_type = "image" if url else ("video" if video else "")
    if not title or not expl or not media_type:
        return None
    return {
        "title": title,
        "date": day.isoformat(),
        "explanation": expl[:_APOD_EXPL_MAX],
        "url": url or video,
        "hdurl": hdurl,
        "media_type": media_type,
        "page_url": str(post.get("link") or ""),
        "source": "science.nasa.gov",
    }


async def _apod_new(day: date_cls | None) -> tuple[dict | None, str, bool]:
    """The NASA Science fallback for one day (None = the newest).
    Returns (record, why_not, not_found) — not_found=True means the site
    answered fine but has no post for that day."""
    if day is None:
        queries = [{"search": "APOD:", "search_columns[]": "post_title", "orderby": "date",
                    "order": "desc", "per_page": "10", "_fields": _APOD_WP_FIELDS}]
    else:
        mon = _APOD_MONTHS[day.month - 1]
        queries = [  # title phrase first, then the publish-date window; either may hit
            {"search": f'"APOD: {day.year} {mon.title()} {day.day}"',
             "search_columns[]": "post_title", "per_page": "20", "_fields": _APOD_WP_FIELDS},
            {"after": f"{day.isoformat()}T00:00:00",
             "before": f"{(day + timedelta(days=1)).isoformat()}T00:00:00",
             "per_page": "20", "_fields": _APOD_WP_FIELDS},
        ]
    err, saw_ok = "", False
    try:
        for params in queries:
            resp = await _apod_http(_APOD_WP, params, 20.0)
            if resp.status_code != 200:
                err = _http_fail(resp)
                continue
            try:
                posts = resp.json()
            except Exception:  # noqa: BLE001
                posts = None
            if not isinstance(posts, list):
                err = "unexpected JSON shape"
                continue
            saw_ok = True
            for post in posts:
                if not isinstance(post, dict):
                    continue
                pday = _apod_slug_date(str(post.get("slug") or ""))
                if pday is None or (day is not None and pday != day):
                    continue
                rec = _apod_parse_post(post)
                if rec:
                    return rec, "", False
                err = "page structure didn't match (no title/explanation/image found)"
    except httpx.TimeoutException:
        return None, "timeout", False
    except Exception as e:  # noqa: BLE001
        return None, type(e).__name__, False
    if saw_ok and not err:
        return None, f"no post for {day.isoformat() if day else 'any recent day'}", True
    return None, err or "unknown error", False


def _apod_view(rec: dict, note: str = "", **extra) -> dict:
    out = {"ok": True, **{k: rec.get(k, "") for k in _APOD_FIELDS}, **extra}
    out["note"] = note
    return out


async def _apod_seen(out: dict) -> dict:
    """A picture was shown: remember it (kind=apod). Returns out unchanged."""
    if out.get("ok") and out.get("date"):
        await reads.aput(reads.store(), "apod:" + str(out["date"]), {
            "kind": "apod", "date": str(out["date"]),
            "title": str(out.get("title") or "")[:200],
            "page_url": str(out.get("page_url") or "")})
    return out


def _apod_fail(note: str) -> dict:
    """No picture to show. The receipt carries tonight's moon (configured
    location, computed locally) as plain facts; ok stays false."""
    out = _err(note)
    try:
        almanac = sky.compute(datetime.now(config.local_tz()).date())
        out["moon_tonight"] = {"phase": almanac["moon_phase"],
                               "illumination": almanac["moon_illumination"]}
    except Exception as e:  # noqa: BLE001 — an extra field; leave it out if it fails
        log.warning("apod: moon_tonight unavailable: %s", type(e).__name__)
    return out


@mcp.tool()
async def apod(date: str = "") -> dict:
    """NASA Astronomy Picture of the Day: title, an astronomer's explanation,
    and the image URL. Pictures you look at are remembered locally (date,
    title) — the user can turn this off.

    Args:
        date: "YYYY-MM-DD"; empty = the newest. NASA publishes on US Eastern
              time, so a given day may not be up yet — the note says so;
              no other day is substituted.

    Returns:
        {ok, title, date, explanation, url, hdurl, media_type, page_url,
         source, note}. When NASA is unreachable, the newest cached picture
        comes back with stale=true and the note names its date. When nothing
        can be shown (ok=false), moon_tonight={phase, illumination} is
        attached: tonight's moon at the configured location.
    """
    day = None
    if date:
        try:
            day = date_cls.fromisoformat(date)
        except ValueError:
            return _err(f"date must be YYYY-MM-DD, got: {date!r}")
    cache = _apod_store()
    if day is not None:
        cached = cache.get(day.isoformat())
        if cached:
            return await _apod_seen(_apod_view(cached))

    rec, err_old = await _apod_old(day.isoformat() if day else "")
    err_new, not_found = "", False
    if rec is None:
        rec, err_new, not_found = await _apod_new(day)
    if rec is not None:
        if rec.get("date"):  # no date from the classic endpoint = don't cache (no key)
            await asyncio.to_thread(cache.put, rec["date"],
                                    {k: rec.get(k, "") for k in _APOD_FIELDS})
        note = ("using DEMO_KEY (≈50 req/day); free personal keys at api.nasa.gov"
                if rec.get("source") == "api.nasa.gov" and config.NASA_API_KEY == "DEMO_KEY"
                else "")
        return await _apod_seen(_apod_view(rec, note=note))

    reasons = f"api.nasa.gov: {err_old}; science.nasa.gov: {err_new}"
    if not_found:  # the site is fine, it just has no such day — don't substitute
        return _apod_fail(f"NASA has no picture for that day ({reasons})"
                          + (" — today's may not be up yet; call without a date for the "
                             "newest" if day else ""))
    latest = max(cache.items(), key=lambda kv: kv[0], default=None)
    if latest is not None:
        return await _apod_seen(_apod_view(
            latest[1], stale=True,
            note=f"NASA is unreachable right now ({reasons}); this is the newest "
                 f"cached picture, from {latest[0]}"))
    return _apod_fail(f"NASA APOD unreachable: {reasons}")


# ─── 6. daily_art ────────────────────────────────────────────────
# Source = Cleveland Museum of Art Open Access (CC0, no key). Don't switch
# back to the Art Institute of Chicago: its metadata API is open, but the
# whole www.artic.edu domain (IIIF images and artwork pages included) sits
# behind a Cloudflare browser challenge, so every URL it yields is a dead
# link for anything that isn't a real browser (verified 2026-08-24).

_CMA_BASE = "https://openaccess-api.clevelandart.org/api/artworks/"
_CMA_FILTERS = [("cc0", "1"), ("has_image", "1")]

# The piece of the day: index = (day ordinal × P + seed) mod total, P a prime
# larger than any plausible total, seed = this install's random seed (so each
# home has its own order; the same porch sees one painting all day). P and
# total are coprime, so two days d apart get the same index only when total
# divides d — while the collection size stays the same, no repeat for `total`
# days, over the whole collection; the seed only shifts the sequence (total = the API's info.total for the CC0-with-image
# filter, 41905 on 2026-12-08). The old pick was ordinal mod 90 over the
# first 900 works: 90 distinct results, then a loop.
# Verified 2026-12-08: the default order is stable between calls and
# skip=40000 is honored.
_ART_PRIME = 1000003
_ART_BATCH = 5      # fetch 5 from the index, take the first with an image
_ART_KW_POOL = 10   # keyword search: candidates per page
_ART_KW_PAGES = 2
_ART_ABOUT_MAX = 600
_ART_SEEN_DAYS = 90  # keyword search skips works shown within this window


def _install_seed() -> int:
    return install_seed(config.CACHE_DIR)


def _art_seq(day: date_cls, total: int, seed: int = 0) -> int:
    """Deterministic index from the date and this install's seed — on one
    porch, every ask on the same day gets the same painting (that is what
    makes it 'daily'); another home has its own order."""
    return (day.toordinal() * _ART_PRIME + seed) % total if total > 0 else 0


def _cma_image_url(art: dict) -> str:
    return ((art.get("images") or {}).get("web") or {}).get("url", "")


def _art_about(art: dict) -> str:
    """The museum's did_you_know + description, HTML stripped, at most 600
    characters (a cut is marked with …)."""
    parts = [_html_text(BeautifulSoup(art.get(k) or "", "html.parser"))
             for k in ("did_you_know", "description")]
    text = " ".join(x for x in parts if x)
    if len(text) > _ART_ABOUT_MAX:
        text = text[:_ART_ABOUT_MAX - 1].rstrip() + "…"
    return text


def _art_key(art: dict) -> str:
    """The artwork's id in the Cleveland API; its page URL if it has none."""
    aid = art.get("id")
    return str(aid) if aid not in (None, "") else str(art.get("url") or "")


async def _art_seen(art: dict) -> None:
    key = _art_key(art)
    if key:
        await reads.aput(reads.store(), "art:" + key, {
            "kind": "art", "id": art.get("id") if art.get("id") is not None else "",
            "title": str(art.get("title") or "")[:200], "page_url": str(art.get("url") or ""),
            "date": reads.today().isoformat()})


def _art_view(art: dict) -> dict:
    return {
        "ok": True,
        "title": art.get("title", ""),
        "artist": "; ".join(c.get("description", "") for c in (art.get("creators") or [])
                            if c.get("description")),
        "date": art.get("creation_date", ""),
        "medium": art.get("technique", ""),
        "image_url": _cma_image_url(art),
        "page_url": art.get("url", ""),
        "about": _art_about(art),
        "note": "",
    }


@mcp.tool()
async def daily_art(keyword: str = "") -> dict:
    """One artwork a day from the Cleveland Museum of Art's CC0 open-access
    collection (no API key needed).

    Without a keyword: the piece of the day, drawn from the whole collection
    (seeded by the date and this install, so repeat calls on the same day
    return the same artwork; another home has its own order).
    With a keyword: one of the top search results, picked by date and
    skipping works you were shown in the last 90 days (English terms hit
    best — "monet", "cat", "moon"). Artworks you are shown are remembered
    locally (id, title, day) — the user can turn this off.

    Returns:
        {ok, title, artist, date, medium, image_url, page_url, about, note}
        about = the museum's own notes on the piece (≤600 characters)
    """
    today = datetime.now(config.local_tz()).date()
    base = list(_CMA_FILTERS)
    if keyword:
        st = reads.store()
        seen = reads.recent_keys(st, "art:", _ART_SEEN_DAYS)
        first: list[dict] = []
        pick = None
        checked = 0
        for page in range(_ART_KW_PAGES):
            params = base + [("q", keyword), ("limit", str(_ART_KW_POOL))]
            if page:
                params.append(("skip", str(page * _ART_KW_POOL)))
            data, gerr = await net.get_json(_CMA_BASE, params=params, timeout=20.0)
            if data is None:
                if page == 0:
                    return _err(f"Cleveland Museum of Art API unreachable: {gerr}")
                break   # next page failed: fall back to the first page below
            raw = list(data.get("data") or [])[:_ART_KW_POOL]
            arts = [a for a in raw if _cma_image_url(a)]
            if page == 0:
                if not arts:
                    return _err("no open-access artworks with images found "
                                f"(keyword={keyword!r})")
                first = arts
            checked += len(arts)
            fresh = [a for a in arts if _art_key(a) not in seen]
            if fresh:
                pick = fresh[(today.toordinal() + _install_seed()) % len(fresh)]
                break
            if st is None or len(raw) < _ART_KW_POOL:   # memory off / no next page
                break
        all_seen = pick is None
        if all_seen:
            pick = first[(today.toordinal() + _install_seed()) % len(first)]
        await _art_seen(pick)
        out = _art_view(pick)
        if all_seen:
            out["note"] = (f"all {checked} artworks with images in the top results for "
                           f"{keyword!r} were shown in the last {_ART_SEEN_DAYS} days")
        return out

    # The piece of the day: ask for the total (limit=1, same filters), then
    # fetch 5 from the index; an index in the last 4 wraps to the start.
    head, gerr = await net.get_json(_CMA_BASE, params=base + [("limit", "1")], timeout=20.0)
    if head is None:
        return _err(f"Cleveland Museum of Art API unreachable: {gerr}")
    try:
        total = int((head.get("info") or {}).get("total") or 0)
    except (TypeError, ValueError):
        total = 0
    if total <= 0:
        return _err("no open-access artworks with images found (the API reported no total)")
    seq = _art_seq(today, total, _install_seed())
    batch_n = min(_ART_BATCH, total)
    data, gerr = await net.get_json(
        _CMA_BASE, params=base + [("skip", str(seq)), ("limit", str(batch_n))], timeout=20.0)
    if data is None:
        return _err(f"Cleveland Museum of Art API unreachable: {gerr}")
    arts = list(data.get("data") or [])[:batch_n]
    short = batch_n - len(arts)
    if short > 0 and seq + batch_n > total:
        wrap, gerr = await net.get_json(
            _CMA_BASE, params=base + [("skip", "0"), ("limit", str(short))], timeout=20.0)
        if wrap is None:
            return _err(f"Cleveland Museum of Art API unreachable: {gerr}")
        arts += list(wrap.get("data") or [])[:short]
    for a in arts:
        if _cma_image_url(a):
            await _art_seen(a)
            return _art_view(a)
    return _err(f"none of the {len(arts)} artworks from today's index {seq} "
                f"has an image (total={total})")


# ─── 7. arxiv_new ────────────────────────────────────────────────

@mcp.tool()
async def arxiv_new(category: str = "cs.AI", limit: int = 8) -> dict:
    """Newest arXiv papers in a category: title + authors + abstract.

    Args:
        category: arXiv category, e.g. cs.AI / cs.CL / astro-ph.EP / math.HO
        limit: max papers returned (default 8)

    Returns:
        {ok, category, papers: [{title, authors, summary, link, published}], note}
    """
    if not re.fullmatch(r"[a-z-]+(\.[A-Za-z-]+)?", category):
        return _err(f"malformed category: {category!r} (examples: cs.AI / astro-ph.EP)",
                    papers=[])
    params = {
        "search_query": f"cat:{category}",
        "sortBy": "submittedDate", "sortOrder": "descending",
        "max_results": str(max(1, min(limit, 20))),
    }
    try:
        async with httpx.AsyncClient(timeout=20.0, follow_redirects=True) as client:
            async with client.stream("GET", "https://export.arxiv.org/api/query",
                                     params=params, headers=net.UA) as resp:
                if resp.status_code != 200:
                    return _err(f"arXiv HTTP {resp.status_code}", papers=[])
                body = bytearray()
                async for chunk in resp.aiter_bytes():   # same cap as feeds, streamed
                    body += chunk
                    if len(body) > feeds.FEED_MAX_BYTES:
                        return _err("arXiv response too large (over "
                                    f"{feeds.FEED_MAX_BYTES // (1024 * 1024)} MB)", papers=[])
        # feedparser is synchronous; keep it off the event loop.
        parsed = await asyncio.to_thread(feedparser.parse, bytes(body))
    except httpx.TimeoutException:
        return _err("arXiv timed out", papers=[])
    except Exception as e:  # noqa: BLE001
        return _err(f"arXiv failed: {type(e).__name__}", papers=[])
    papers = []
    for e in parsed.entries:
        authors = [a.get("name", "") for a in e.get("authors", [])]
        papers.append({
            "title": net.strip_html(e.get("title", ""), 250),
            "authors": ", ".join(authors[:3]) + (" et al." if len(authors) > 3 else ""),
            "summary": net.strip_html(e.get("summary", ""), 400),
            "link": e.get("link", ""),
            "published": e.get("published", "")[:10],
        })
    if not papers:
        return _err(f"zero results for category {category} (typo in the category?)",
                    papers=[])
    return {"ok": True, "category": category, "papers": papers, "note": ""}


# ─── 8. daily_poem ───────────────────────────────────────────────

def _poem_token_path():
    return config.CACHE_DIR / "jinrishici_token.json"


async def _poem_token(client: httpx.AsyncClient) -> tuple[str, str]:
    """Jinrishici token: an anonymous, registration-free rate-limit ticket
    (not an account). Fetched on first use, cached on disk. A failed cache
    write only logs — next call re-fetches, harmless. Returns (token, err)."""
    async with _poem_token_lock:
        p = _poem_token_path()
        try:
            cached = json.loads(p.read_text(encoding="utf-8"))
            if cached.get("token"):
                return cached["token"], ""
        except (OSError, ValueError, AttributeError):
            pass
        try:
            resp = await client.get("https://v2.jinrishici.com/token", headers=net.UA)
            token = resp.json().get("data", "")
        except Exception as e:  # noqa: BLE001
            return "", f"token fetch failed: {type(e).__name__}"
        if not isinstance(token, str) or not token:
            return "", "token fetch failed: empty response"
        try:
            p.parent.mkdir(parents=True, exist_ok=True)
            tmp = p.with_suffix(".tmp")
            tmp.write_text(json.dumps({"token": token}), encoding="utf-8")
            os.replace(tmp, p)  # atomic; no half-written files
        except OSError as e:
            log.warning("poem token cache write failed (will re-fetch next time): %s", e)
        return token, ""


async def _poem_drop_token(token: str) -> None:
    """Forget the cached token — only if the cache still holds this one, so a
    concurrent call's freshly fetched token survives. Failures only log."""
    async with _poem_token_lock:
        p = _poem_token_path()
        try:
            if json.loads(p.read_text(encoding="utf-8")).get("token") == token:
                p.unlink()
        except (OSError, ValueError, AttributeError) as e:
            log.info("poem token cache not dropped: %s", type(e).__name__)


def _poem_body_ok(body) -> bool:
    return (isinstance(body, dict) and body.get("status") == "success"
            and isinstance(body.get("data"), dict))


# Lines drawn in the last 60 days are drawn again, at most twice (= at most
# two extra free calls); if it still repeats, it is returned anyway.
_POEM_DEDUP_DAYS = 60
_POEM_REDRAWS = 2


async def _poem_fetch(client: httpx.AsyncClient) -> tuple[dict | None, str]:
    """One line. Returns (successful body, failure note); never raises.
    Self-healing token: a non-success answer (or a body that is not an
    object) drops the cached token, fetches a new one and retries once.
    Known side effect: Jinrishici de-duplicates per token, so a new token
    starts its history afresh and repeats can briefly become more likely."""
    body = None
    try:
        for attempt in (0, 1):
            token, terr = await _poem_token(client)
            if not token:
                return None, f"jinrishici: {terr}"
            resp = await client.get("https://v2.jinrishici.com/sentence",
                                    headers={**net.UA, "X-User-Token": token})
            try:
                body = resp.json()
            except ValueError:
                body = getattr(resp, "text", "") or ""
            if _poem_body_ok(body):
                return body, ""
            if attempt == 0:
                log.warning("jinrishici answered an error; dropping the token and retrying: %s",
                            str(body)[:120])
                await _poem_drop_token(token)
    except httpx.TimeoutException:
        return None, "jinrishici timed out"
    except Exception as e:  # noqa: BLE001
        return None, f"jinrishici failed: {type(e).__name__}"
    return None, f"jinrishici returned an error (after a fresh token): {str(body)[:120]}"


def _poem_sentence(body: dict) -> str:
    return str(body["data"].get("content", "") or "").strip()[:200]


@mcp.tool()
async def daily_poem() -> dict:
    """A line of classical Chinese poetry matched to the season and hour, with
    its source poem in full. Powered by the Jinrishici (今日诗词) API; content
    is in Chinese — that is the point, not a bug. Lines drawn in the last 60
    days are drawn again (up to twice). Lines you draw are remembered locally
    — the user can turn this off.

    Returns:
        {ok, sentence, title, dynasty, author, full, note}
    """
    st = reads.store()
    seen = reads.recent_keys(st, "poem:", _POEM_DEDUP_DAYS)
    async with httpx.AsyncClient(timeout=15.0, follow_redirects=True) as client:
        body, perr = await _poem_fetch(client)
        if body is None:
            return _err(perr)
        for _ in range(_POEM_REDRAWS):
            if _poem_sentence(body) not in seen:
                break
            again, perr = await _poem_fetch(client)
            if again is None:   # the redraw failed: keep the line in hand
                log.info("poem redraw failed, returning the repeat: %s", perr)
                break
            body = again
    data = body["data"]
    origin = data.get("origin") if isinstance(data.get("origin"), dict) else {}
    full = origin.get("content") or []
    out = {
        "ok": True,
        "sentence": data.get("content", ""),
        "title": origin.get("title", ""),
        "dynasty": origin.get("dynasty", ""),
        "author": origin.get("author", ""),
        "full": "\n".join(str(x) for x in full) if isinstance(full, list) else str(full),
        "note": "",
    }
    sentence = _poem_sentence(body)
    if sentence:
        await reads.aput(st, "poem:" + sentence, {
            "kind": "poem", "sentence": sentence, "author": str(out["author"])[:100],
            "title": str(out["title"])[:200], "date": reads.today().isoformat()})
    return out


# ─── 9. on_this_day ──────────────────────────────────────────────

_OTD_KINDS = ("selected", "births", "deaths", "events", "holidays")


def _otd_pick(items: list, n: int, day: date_cls, kind: str, lang: str,
              seed: int = 0) -> list:
    """Seeded by the full date and this install's seed: the same day of the
    same year gives the same batch on one porch, next year's same day gives
    another, and another home gets its own batch (taking the first N would
    give the same items every year, everywhere). Picked items keep the API's
    order."""
    if len(items) <= n:
        return list(items)
    rng = random.Random(f"{seed}|{day.isoformat()}|{kind}|{lang}")
    return [items[i] for i in sorted(rng.sample(range(len(items)), n))]


@mcp.tool()
async def on_this_day(lang: str = "en", limit: int = 8, kind: str = "selected") -> dict:
    """Wikipedia's "on this day". On this porch the same date gives the same
    batch all day (and a different one next year); each home gets its own.

    Note: this Wikipedia API serves a subset of languages (en/de/fr/es/pt/ru
    and a few more); unsupported languages 404.

    Args:
        lang: Wikipedia language code (default en)
        limit: max items returned (default 8)
        kind: selected (curated events, default) / births / deaths /
              events (all events) / holidays

    Returns:
        {ok, date, kind, events: [{year, text}], note}
    """
    if not re.fullmatch(r"[a-z]{2,8}", lang):
        return _err(f"malformed language code: {lang!r}", events=[])
    kind = (kind or "selected").strip().lower()
    if kind not in _OTD_KINDS:
        return _err(f"kind must be one of: {', '.join(_OTD_KINDS)}; got {kind!r}", events=[])
    now = datetime.now(config.local_tz())
    url = (f"https://{lang}.wikipedia.org/api/rest_v1/feed/onthisday/{kind}"
           f"/{now.month:02d}/{now.day:02d}")
    data, gerr = await net.get_json(url, timeout=15.0)
    if data is None:
        note = f"Wikipedia ({lang}) unreachable: {gerr}"
        if gerr == "HTTP 404":
            note += " — this language may not support the API; try lang='en'"
        return _err(note, events=[])
    items = [e for e in (data.get(kind) or []) if isinstance(e, dict)]
    picked = _otd_pick(items, max(1, min(int(limit), 20)), now.date(), kind, lang,
                       _install_seed())
    events = [{"year": e.get("year"), "text": e.get("text", "")} for e in picked]
    return {"ok": True, "date": now.strftime("%m-%d"), "kind": kind, "events": events,
            "note": "" if events else f"no {kind} items for today"}


# ─── 10. the hobby corner ────────────────────────────────────────

@mcp.tool()
async def hobby_corner(topic: str = "", per_topic: int = 3) -> dict:
    """News on the user's own hobbies: the latest few items for each topic
    they picked (hobby_add), plus shelf sources tagged "hobby".

    Keyword topics are matched by Bing News, newest first. Near-identical
    headlines about the same story are merged (also_reported counts the
    extras); headlines containing a topic's exclude words are dropped. Every
    url is the publisher's own page — pass it to web_read for the full text.
    Items whose url you already read with web_read on an earlier day carry
    read_before. A source that fails says why on its own row; the others
    still return.

    Args:
        topic: only this topic or hobby-tagged shelf name (empty = all)
        per_topic: items per topic/source, 1-10 (default 3)

    Returns:
        {ok, hobbies: [{topic, kind: "keyword"|"site", ok, note,
          items: [{title, url, site, published, summary, also_reported, read_before?}]}],
         note}
    """
    per = max(1, min(int(per_topic or 3), hobby.PER_SOURCE_MAX))
    out = await hobby.corner(per, (topic or "").strip())
    for row in out.get("hobbies") or []:
        _mark_read_before(row.get("items") or [], "url")
    return out


@mcp.tool()
async def hobby_add(topic: str, exclude: str = "", picked_by: str = "") -> dict:
    """Add a hobby topic to the hobby corner (or update its exclude words).
    The topic is checked with one real Bing News fetch before it is saved;
    the receipt shows what that fetch found, so you can judge whether the
    keyword matches what the user means.

    Args:
        topic: a keyword in any language, e.g. "sourdough", "大熊猫", "編み物"
               (max 40 characters)
        exclude: comma-separated words; headlines containing any of them are
                 dropped (e.g. "债券, 基金" for 熊猫). Matched locally on the
                 headline text. Replaces the topic's previous exclude list.
        picked_by: free-form provenance — who asked for this topic (optional)

    Returns:
        {ok, topic, exclude, sample: [{title, site}], topics, note}
    """
    t, terr = hobby.clean_topic(topic)
    if terr:
        return _err(terr, topic=topic or "", exclude=[], sample=[], topics=[])
    words, eerr = hobby.parse_exclude(exclude)
    if eerr:
        return _err(eerr, topic=t, exclude=[], sample=[], topics=[])
    probe = await hobby.probe_topic(t)
    if not probe["ok"]:
        return _err(f"not added: {probe['note']}", topic=t, exclude=words,
                    sample=[], topics=[])
    try:
        async with shelf.transaction("hobbies", hobby.lock):
            topics, lerr = hobby.load()
            if lerr:
                return _err(f"not added: {lerr}", topic=t, exclude=words, sample=[], topics=[])
            i = hobby.find(topics, t)
            rec = {"topic": t, "exclude": words,
                   "picked_by": re.sub(r"\s+", " ", str(picked_by or "")).strip()[:hobby.PICKED_BY_MAX],
                   "added": hobby.today()}
            if i >= 0:
                rec["added"] = topics[i].get("added", rec["added"])
                topics[i] = rec
            elif len(topics) >= hobby.TOPICS_MAX:
                return _err(f"not added: the corner holds at most {hobby.TOPICS_MAX} topics; "
                            "hobby_remove one first", topic=t, exclude=words, sample=[],
                            topics=[x["topic"] for x in topics])
            else:
                topics.append(rec)
            try:
                hobby.save(topics)
            except OSError as e:
                return _err(f"couldn't write hobbies.json ({type(e).__name__}) — "
                            "check ENGAWA_CACHE_DIR is writable", topic=t, exclude=words,
                            sample=[], topics=[])
    except shelf.WriteBlocked as e:
        return _err(f"not added: {e}", topic=t, exclude=words, sample=[], topics=[])
    items = [it for it in probe["items"] if not hobby.excluded(it["title"], words)]
    sample = [{"title": it["title"], "site": it["site"]} for it in items[:5]]
    note = "updated" if i >= 0 else "added"
    if not sample:
        note += "; no recent news for it right now — it stays in the corner and will show up when there is"
    if probe.get("note"):
        note += f"; {probe['note']}"
    return {"ok": True, "topic": t, "exclude": words, "sample": sample,
            "topics": [x["topic"] for x in topics], "note": note}


@mcp.tool()
async def hobby_remove(topic: str) -> dict:
    """Remove a hobby topic from the hobby corner. (Hobby-tagged shelf sites
    are removed with shelf_remove.)

    Args:
        topic: the topic as listed by hobby_corner

    Returns:
        {ok, topic, topics, note}
    """
    try:
        async with shelf.transaction("hobbies", hobby.lock):
            topics, lerr = hobby.load()
            if lerr:
                return _err(f"not removed: {lerr}", topic=topic or "", topics=[])
            i = hobby.find(topics, topic or "")
            if i < 0:
                return _err(f"no hobby topic named '{topic}'", topic=topic or "",
                            topics=[x["topic"] for x in topics])
            gone = topics.pop(i)
            try:
                hobby.save(topics)
            except OSError as e:
                return _err(f"couldn't write hobbies.json ({type(e).__name__})",
                            topic=gone["topic"], topics=[])
    except shelf.WriteBlocked as e:
        return _err(f"not removed: {e}", topic=topic or "", topics=[])
    return {"ok": True, "topic": gone["topic"], "topics": [x["topic"] for x in topics],
            "note": "removed"}
