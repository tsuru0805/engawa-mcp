"""Page fetching and article extraction for web_read.

Two-lane design: httpx + readability first (covers most article pages in
milliseconds), and if the extracted text is suspiciously short — the classic
SPA signature — fall back to a real browser render via Playwright.

Playwright is an optional extra (the `[browser]` extra, see README; then
`playwright install chromium`). Without it the static lane still works and
SPA pages report why they came back thin.
"""
from __future__ import annotations

import asyncio
import time
from urllib.parse import urljoin

import httpx
from bs4 import BeautifulSoup
from readability import Document

from . import net

# A browser-ish UA for the static lane; plenty of sites serve bots a stub.
BROWSER_HEADERS = {
    "User-Agent": ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) "
                   "AppleWebKit/537.36 (KHTML, like Gecko) "
                   "Chrome/131.0.0.0 Safari/537.36"),
    "Accept": ("text/html,application/xhtml+xml,application/xml;q=0.9,"
               "image/avif,image/webp,*/*;q=0.8"),
    "Accept-Language": "en-US,en;q=0.9",
}

# Static text shorter than this ⇒ probably an SPA shell, try the browser lane.
SPA_CONTENT_THRESHOLD = 500
MAX_LINKS = 20
PAGE_MAX_BYTES = 20 * 1024 * 1024        # per-response cap, streamed in
AGGREGATE_MAX_BYTES = 64 * 1024 * 1024   # per-render cap across all requests

# Production Chromium hardening — module-level so tests pin the real launch
# configuration instead of a copy that could drift.
CHROMIUM_ARGS = [
    # WebRTC can emit STUN over UDP without ever hitting the route layer — a
    # direct network path around the guard. With no proxy configured, this
    # policy silences it (probe-verified: ICE gathering yields zero candidates).
    "--force-webrtc-ip-handling-policy=disable_non_proxied_udp",
    # QUIC would let WebTransport talk UDP around the guard.
    "--disable-quic",
    # The renderer needs no DNS at all — every fetch is fulfilled from our
    # side. Mapping every name to NXDOMAIN kills speculative networking
    # (DNS prefetch, preconnect) and anything else that might slip past the
    # route layer by name. Routed+fulfilled requests never resolve, so this
    # costs nothing.
    "--host-resolver-rules=MAP * ~NOTFOUND",
]

# Belt to the flags' braces: remove the WebRTC/WebTransport entry points from
# every document in the context. The IP-handling policy already blocks the
# UDP path; this also closes TURN-over-TCP by leaving no API to reach it.
WEBRTC_KILL_SCRIPT = """
for (const k of ["RTCPeerConnection", "webkitRTCPeerConnection",
                 "RTCIceGatherer", "WebTransport"]) {
  try {
    Object.defineProperty(window, k,
      {value: undefined, configurable: false, writable: false});
  } catch (e) {}
}
"""

# Test seam: injected into guarded_get so the static lane's redirect handling
# is testable with httpx.MockTransport. None in production.
_TRANSPORT_FOR_TESTS = None

# At most this many Chromium renders at once. Only the browser lane is
# limited — static fetches are cheap and run freely in parallel.
DYNAMIC_CONCURRENCY = 2
# Extracted text is kept this long so paging through a long article with
# `offset` (or re-reading it within the window) does not re-fetch it.
PAGE_CACHE_TTL_S = 600.0
PAGE_CACHE_MAX = 32

_dynamic_sem: tuple[asyncio.AbstractEventLoop, asyncio.Semaphore] | None = None
_page_cache: dict[str, tuple[float, dict]] = {}


async def _fetch_static(url: str) -> dict:
    """Fetch raw HTML through the guarded, DNS-pinned lane (net.guarded_get):
    every redirect hop is vetted before it is followed. Returns
    {html, err, renderable, status, final_url}; empty html = failure.
    renderable=False means the browser lane won't help either: a PDF or image
    is not a page, and a request guarded_get refused outright (private
    target, redirect loop, oversize) would be refused the same way there —
    the browser's own navigation goes through the same guarded_get."""
    out = {"html": "", "err": "", "renderable": True, "status": None, "final_url": ""}
    try:
        resp, err = await net.guarded_get(url, timeout=20.0,
                                          headers=BROWSER_HEADERS,
                                          max_bytes=PAGE_MAX_BYTES,
                                          transport=_TRANSPORT_FOR_TESTS)
    except httpx.TimeoutException:
        out["err"] = "static fetch timed out"
        return out
    except Exception as e:  # noqa: BLE001
        out["err"] = f"static fetch failed: {type(e).__name__}"
        return out
    if resp is None:
        out["err"] = err or "static fetch failed"
        out["renderable"] = False
        return out
    out["status"] = resp.status_code
    out["final_url"] = str(getattr(resp, "logical_url", "") or "")
    if resp.status_code != 200:
        out["err"] = f"HTTP {resp.status_code}"
        return out
    ctype = (resp.headers.get("content-type") or "").lower()
    if ctype and not any(t in ctype for t in ("html", "xml", "text")):
        # Content-type says binary (PDF, image, zip…). The browser lane can't
        # help — a PDF triggers a download, not a page — so don't waste a
        # Chromium launch. But some misconfigured servers send real HTML as
        # application/octet-stream; sniff the first bytes before giving up.
        head = (resp.content or b"")[:512].lstrip().lower()
        if not head.startswith((b"<!doctype", b"<html")):
            out["err"] = f"not a readable web page (content-type: {ctype.split(';')[0].strip()})"
            out["renderable"] = False
            return out
    out["html"] = resp.text
    return out


def _dyn_sem() -> asyncio.Semaphore:
    """The render limit, one per event loop (a semaphore cannot cross loops,
    and tests run each case on a fresh one)."""
    global _dynamic_sem
    loop = asyncio.get_running_loop()
    if _dynamic_sem is None or _dynamic_sem[0] is not loop:
        _dynamic_sem = (loop, asyncio.Semaphore(DYNAMIC_CONCURRENCY))
    return _dynamic_sem[1]


async def _fetch_dynamic(url: str) -> tuple[str, str, int | None]:
    """Render with a headless Chromium (Playwright). Returns
    (html, error_note, HTTP status of the main navigation).

    The context is ephemeral — no profile directory, so no cookies, history,
    or cache survive the call.

    Guard posture in this lane: the browser never touches the network. Every
    request the page makes (navigation, subresources, popups, workers' HTTP)
    is intercepted and performed by the same DNS-pinned guarded_get the HTTP
    lane uses, then fulfilled back into the renderer — so the pin, per-hop
    redirect vetting, and size caps all apply here too. WebSockets are blocked
    outright (a read-only article renderer has no business opening one), as
    are non-GET requests and service workers; WebRTC's direct-UDP path and
    QUIC (WebTransport's carrier) are disabled at browser launch, since
    neither passes through the route layer. Known trade-off: redirects
    collapse into the original request, so page.url stays the pre-redirect
    URL; relative links are resolved by the extractor against the caller's
    URL, which matches that behavior.
    """
    try:
        from playwright.async_api import async_playwright
    except ImportError:
        return "", ("dynamic rendering unavailable — install the optional "
                    "browser lane: pip install 'engawa-mcp[browser] @ "
                    "git+https://github.com/tsuru0805/engawa-mcp' && "
                    "playwright install chromium"), None

    # Aggregate page budget (hard cap AGGREGATE_MAX_BYTES). Each request
    # reserves min(PAGE_MAX_BYTES, what is left) before it fetches and refunds
    # the unused part afterwards, so concurrent handlers can never each buffer
    # a full-size response against a stale balance. When the balance cannot
    # cover a full share while other requests are still in flight, the
    # request *waits* for their refunds instead of being refused: 64 MB /
    # 20 MB would otherwise admit only three parallel subresources, and a page
    # firing a few dozen scripts at once lost most of them (seen live: a
    # GitHub listing went from 1141 to 43 characters of text). A request is
    # refused only when the budget is spent and nothing is left to refund —
    # i.e. the page really did exceed the cap.
    budget = {"left": AGGREGATE_MAX_BYTES, "inflight": 0}
    cond = asyncio.Condition()

    async def _reserve() -> int:
        async with cond:
            while budget["left"] < PAGE_MAX_BYTES and budget["inflight"] > 0:
                await cond.wait()
            reserved = min(PAGE_MAX_BYTES, budget["left"])
            if reserved <= 0:
                return 0
            budget["left"] -= reserved
            budget["inflight"] += 1
            return reserved

    async def _settle(reserved: int, used: int) -> None:
        async with cond:
            budget["left"] += reserved - used
            budget["inflight"] -= 1
            cond.notify_all()

    async def _guard_route(route):
        reserved = 0
        used = 0
        try:
            if route.request.method != "GET":
                await route.abort()
                return
            reserved = await _reserve()
            if reserved <= 0:
                await route.abort()
                return
            fwd = {k: v for k, v in (route.request.headers or {}).items()
                   if k.lower() not in ("host", "content-length", "cookie")}
            resp, _err = await net.guarded_get(route.request.url, timeout=20.0,
                                               headers=fwd,
                                               max_bytes=reserved,
                                               transport=_TRANSPORT_FOR_TESTS)
            if resp is None:
                await route.abort()
                return
            used = len(resp.content)
            # set-cookie dropped: fulfill() takes a flat dict, so repeated
            # Set-Cookie fields would merge into one invalid value — and the
            # ephemeral context has no business keeping cookies anyway.
            await route.fulfill(status=resp.status_code,
                                headers={k: v for k, v in resp.headers.items()
                                         if k.lower() != "set-cookie"},
                                body=resp.content)
        except Exception:  # noqa: BLE001 — guard failure = don't fetch
            try:
                await route.abort()
            except Exception:  # noqa: BLE001
                pass
        finally:
            if reserved > 0:
                await _settle(reserved, used)

    async def _ws_block(ws_route):
        # Not calling connect_to_server() leaves the socket mocked — the
        # renderer sees a WebSocket that never reaches any real host.
        return

    async with _dyn_sem():
        try:
            async with async_playwright() as p:
                browser = await p.chromium.launch(headless=True, args=CHROMIUM_ARGS)
                try:
                    ctx = await browser.new_context(
                        user_agent=BROWSER_HEADERS["User-Agent"],
                        viewport={"width": 1280, "height": 900},
                        service_workers="block",
                    )
                    await ctx.add_init_script(WEBRTC_KILL_SCRIPT)
                    await ctx.route("**/*", _guard_route)
                    await ctx.route_web_socket("**/*", _ws_block)
                    page = await ctx.new_page()
                    nav = await page.goto(url, wait_until="domcontentloaded", timeout=30000)
                    try:
                        # Give SPA scripts a beat to fill the DOM; not mandatory.
                        await page.wait_for_load_state("networkidle", timeout=8000)
                    except Exception:  # noqa: BLE001
                        pass
                    return await page.content(), "", (nav.status if nav else None)
                finally:
                    await browser.close()
        except Exception as e:  # noqa: BLE001
            return "", f"dynamic render failed: {type(e).__name__}: {str(e)[:120]}", None


def extract(html: str, base_url: str) -> dict:
    """Pull title, article text, and outbound links from raw HTML."""
    title = ""
    content = ""
    try:
        doc = Document(html)
        title = (doc.title() or "").strip()
        article_soup = BeautifulSoup(doc.summary(), "html.parser")
        content = article_soup.get_text(separator="\n").strip()
        content = "\n".join(line.strip() for line in content.split("\n") if line.strip())
    except Exception:  # noqa: BLE001 — readability chokes on odd markup; fall through
        pass

    full_soup = BeautifulSoup(html, "html.parser")
    if not title and full_soup.title and full_soup.title.string:
        title = full_soup.title.string.strip()

    seen: set[str] = set()
    links: list[dict] = []
    for a in full_soup.find_all("a", href=True):
        href = a["href"].strip()
        text = a.get_text(strip=True)
        if not text or len(text) < 2:
            continue
        if href.startswith(("javascript:", "mailto:", "#")):
            continue
        try:
            absolute = urljoin(base_url, href)
        except Exception:  # noqa: BLE001
            continue
        if not absolute.startswith(("http://", "https://")) or absolute in seen:
            continue
        seen.add(absolute)
        links.append({"text": text[:80], "url": absolute})
        if len(links) >= MAX_LINKS:
            break

    return {"title": title, "content": content, "links": links}


def _cache_get(url: str) -> dict | None:
    hit = _page_cache.get(url)
    if not hit:
        return None
    ts, page = hit
    if time.monotonic() - ts > PAGE_CACHE_TTL_S:
        _page_cache.pop(url, None)
        return None
    return page


def _cache_put(url: str, page: dict) -> None:
    now = time.monotonic()
    for k in [k for k, (ts, _) in _page_cache.items() if now - ts > PAGE_CACHE_TTL_S]:
        _page_cache.pop(k, None)
    while len(_page_cache) >= PAGE_CACHE_MAX:
        _page_cache.pop(min(_page_cache, key=lambda k: _page_cache[k][0]), None)
    _page_cache[url] = (now, page)


async def _load(url: str) -> dict:
    """Fetch + extract one whole page (no slicing).
    Returns {ok, title, content, links, note, final_url}."""
    st = await _fetch_static(url)
    # Relative links resolve against the last *hostname* URL of the redirect
    # chain, not the caller's URL (the browser lane keeps the caller's URL,
    # see _fetch_dynamic).
    parsed = extract(st["html"], st["final_url"] or url) if st["html"] else None
    status = st["status"]

    # parsed is None when the static lane produced no HTML. That normally
    # carries an err (a fetch/HTTP/content-type failure); the lone exception
    # — a 200 with an empty body — falls back to a generic message below.
    # The browser lane can still rescue a page whose static text was merely
    # thin; its failure never overwrites the first-hand static reason.
    needs_dynamic = st["renderable"] and (parsed is None
                                         or len(parsed["content"]) < SPA_CONTENT_THRESHOLD)
    if needs_dynamic:
        dyn_html, _dyn_err, dyn_status = await _fetch_dynamic(url)
        if dyn_html:
            parsed = extract(dyn_html, url)
            if dyn_status is not None:
                status = dyn_status

    if parsed is None:
        return {"ok": False, "title": "", "content": "", "links": [],
                "note": st["err"] or "no readable content at that URL",
                "final_url": st["final_url"]}

    # Success receipt: stay quiet unless there's a real signal to flag. The
    # in-progress "trying browser render" chatter never belongs on a success.
    note = ""
    http_ok = status is None or 200 <= status < 300
    if not http_ok:
        # The site answered with an error page (bot wall, 404, 429…): its
        # text is returned, but this is not a successful read.
        note = f"HTTP {status} — the site returned an error page; the text is that page's"
    elif len(parsed["content"]) < 100:
        haystack = (parsed["title"] + parsed["content"]).lower()
        if any(kw in haystack for kw in ("log in", "sign in", "verify")):
            note = "the page may require a login"
    return {"ok": bool(parsed["content"]) and http_ok,
            "title": parsed["title"], "content": parsed["content"],
            "links": parsed["links"], "note": note, "final_url": st["final_url"]}


async def open_page(url: str, offset: int = 0, length: int = 3000) -> dict:
    """Fetch + extract one page. Static lane first, browser lane as fallback.
    A successful extraction is cached for PAGE_CACHE_TTL_S, so paging with
    `offset` does not re-fetch the article.

    Returns {ok, title, content, total_length, links, note, final_url, cached}.
    The URL is assumed to have passed the SSRF guard already (web_read does
    that). final_url = the last hostname URL of the static lane's redirect
    chain ("" when the static lane got no response).
    """
    page = _cache_get(url)
    cached = page is not None
    if page is None:
        page = await _load(url)
        if page["ok"]:
            _cache_put(url, page)
    full = page["content"]
    return {"ok": page["ok"], "title": page["title"],
            "content": full[offset:offset + length] if length else full[offset:],
            "total_length": len(full), "links": list(page["links"]),
            "note": page["note"], "final_url": page["final_url"], "cached": cached}
