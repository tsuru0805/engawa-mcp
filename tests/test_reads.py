"""Reading memory: web_read / rss_read / hobby_corner mark what was read
before; ENGAWA_REMEMBER_READS=0 keeps nothing."""
import json
from datetime import date

import httpx
import pytest

from engawa_mcp import config, feeds, fetching, net, reads, server

ARTICLE = ("<html><head><title>A Long Read</title></head><body><article>"
           + "<p>sentence of body text here </p>" * 40 + "</article></body></html>")


@pytest.fixture(autouse=True)
def tmp_cache(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "CACHE_DIR", tmp_path)
    monkeypatch.setattr(config, "REMEMBER_READS", True)
    fetching._page_cache.clear()
    yield tmp_path
    fetching._page_cache.clear()


@pytest.fixture()
def day(monkeypatch):
    """Controls "today" for the reading memory."""
    box = {"d": date(2026, 12, 1)}
    monkeypatch.setattr(reads, "today", lambda: box["d"])
    return box


def _site(monkeypatch, routes: dict):
    """IP-literal site served by MockTransport; routes: path -> (status, headers, body)."""
    hits = []

    def handler(request):
        hits.append(request.url.path)
        status, headers, body = routes.get(request.url.path, (404, {}, "not found"))
        return httpx.Response(status, headers=headers, text=body)

    async def no_browser(url):
        return "", "dynamic rendering unavailable", None

    monkeypatch.setattr(fetching, "_TRANSPORT_FOR_TESTS", httpx.MockTransport(handler))
    monkeypatch.setattr(fetching, "_fetch_dynamic", no_browser)
    return hits


HTML = {"content-type": "text/html"}


def test_norm_url():
    n = reads.norm_url
    assert n("HTTPS://Example.COM:443/a/?utm_source=x&b=1#frag") == "https://example.com/a?b=1"
    assert n("http://example.com:8080/a/") == "http://example.com:8080/a"
    assert n("https://example.com") == n("https://example.com/")
    assert n("http://[2001:db8::1]:8080/x") == "http://[2001:db8::1]:8080/x"
    assert n("not a url") == "not a url"


async def test_web_read_marks_on_a_later_day_not_the_same_day(monkeypatch, day):
    _site(monkeypatch, {"/a": (200, HTML, ARTICLE)})
    out = await server.web_read("http://93.184.216.34/a")
    assert out["ok"] is True and "read_before" not in out          # first read
    fetching._page_cache.clear()
    out = await server.web_read("http://93.184.216.34/a")
    assert "read_before" not in out                                 # same day: not news
    day["d"] = date(2026, 12, 5)
    fetching._page_cache.clear()
    out = await server.web_read("http://93.184.216.34/a")
    assert out["read_before"] == "12-01"
    rec = json.loads((config.CACHE_DIR / "reads.json").read_text(encoding="utf-8"))
    (key, val), = rec.items()
    assert key == "article:http://93.184.216.34/a"
    assert val["kind"] == "article" and val["title"] == "A Long Read"
    assert val["date"] == "2026-12-05" and val["site"] == "93.184.216.34"


async def test_redirected_read_records_both_addresses(monkeypatch, day):
    _site(monkeypatch, {"/old": (301, {"location": "/new/"}, ""), "/new/": (200, HTML, ARTICLE)})
    out = await server.web_read("http://93.184.216.34/old?utm_medium=rss")
    assert out["ok"] is True
    keys = set(json.loads((config.CACHE_DIR / "reads.json").read_text(encoding="utf-8")))
    assert keys == {"article:http://93.184.216.34/old", "article:http://93.184.216.34/new"}
    day["d"] = date(2026, 12, 2)
    # a feed whose entry links to either address sees the mark
    rss = (b'<?xml version="1.0"?><rss version="2.0"><channel><title>F</title>'
           b"<item><title>via old</title><link>http://93.184.216.34/old</link></item>"
           b"<item><title>via new</title><link>http://93.184.216.34/new#top</link></item>"
           b"<item><title>unread</title><link>http://93.184.216.34/other</link></item>"
           b"</channel></rss>")

    class R:
        status_code, content, headers = 200, rss, {}

    async def fake_get(url, **kw):
        return R(), ""
    monkeypatch.setattr(net, "guarded_get", fake_get)
    out = await server.rss_read("http://93.184.216.34/feed")
    marks = [(e["title"], e.get("read_before")) for e in out["entries"]]
    assert marks == [("via old", "12-01"), ("via new", "12-01"), ("unread", None)]


async def test_paging_and_failed_reads_are_not_recorded(monkeypatch, day):
    _site(monkeypatch, {"/a": (200, HTML, ARTICLE), "/gone": (404, HTML, "<p>no</p>")})
    await server.web_read("http://93.184.216.34/a", offset=500)
    out = await server.web_read("http://93.184.216.34/gone")
    assert out["ok"] is False
    assert not (config.CACHE_DIR / "reads.json").exists()


async def test_remember_off_writes_nothing_and_marks_nothing(monkeypatch, day):
    _site(monkeypatch, {"/a": (200, HTML, ARTICLE)})
    await server.web_read("http://93.184.216.34/a")
    monkeypatch.setattr(config, "REMEMBER_READS", False)
    day["d"] = date(2026, 12, 9)
    fetching._page_cache.clear()
    (config.CACHE_DIR / "reads.json").unlink()
    out = await server.web_read("http://93.184.216.34/a")
    assert out["ok"] is True and "read_before" not in out
    assert not (config.CACHE_DIR / "reads.json").exists()


async def test_receipt_shape_without_memory_matches_with_memory_on_first_read(monkeypatch, day):
    _site(monkeypatch, {"/a": (200, HTML, ARTICLE)})
    on = await server.web_read("http://93.184.216.34/a")
    monkeypatch.setattr(config, "REMEMBER_READS", False)
    fetching._page_cache.clear()
    off = await server.web_read("http://93.184.216.34/a")
    assert on == off


async def test_corrupt_memory_never_breaks_tools(monkeypatch, day):
    (config.CACHE_DIR).mkdir(parents=True, exist_ok=True)
    (config.CACHE_DIR / "reads.json").write_bytes(b"\xff\xfe broken")
    _site(monkeypatch, {"/a": (200, HTML, ARTICLE)})
    out = await server.web_read("http://93.184.216.34/a")
    assert out["ok"] is True and "read_before" not in out
    assert "article:http://93.184.216.34/a" in json.loads(
        (config.CACHE_DIR / "reads.json").read_text(encoding="utf-8"))        # rebuilt by the write


async def test_hobby_corner_items_marked(monkeypatch, day):
    reads.record_article(reads.store(), "https://news.example/story", "", "Story")
    day["d"] = date(2026, 12, 3)

    async def fake_read_feed(url, limit=10):
        return {"ok": True, "note": "", "feed_title": "t", "entries": [
            {"title": "Story about bread", "link": "https://news.example/story",
             "published": "Wed, 02 Dec 2026 08:00:00 GMT", "summary": ""},
            {"title": "Another bread thing entirely different", "link": "https://news.example/x",
             "published": "Wed, 02 Dec 2026 07:00:00 GMT", "summary": ""}]}
    monkeypatch.setattr(feeds, "read_feed", fake_read_feed)
    await server.hobby_add("bread")
    out = await server.hobby_corner()
    items = out["hobbies"][0]["items"]
    assert [i.get("read_before") for i in items] == ["12-01", None]


async def test_memory_off_hides_existing_records_everywhere(monkeypatch, day):
    """Records written while on are not used once the switch is off: no
    read_before on web_read, rss_read or hobby_corner, and nothing new."""
    _site(monkeypatch, {"/a": (200, HTML, ARTICLE)})
    await server.web_read("http://93.184.216.34/a")
    before = (config.CACHE_DIR / "reads.json").read_bytes()
    monkeypatch.setattr(config, "REMEMBER_READS", False)
    day["d"] = date(2026, 12, 9)
    fetching._page_cache.clear()
    out = await server.web_read("http://93.184.216.34/a")
    assert out["ok"] is True and "read_before" not in out

    rss = (b'<?xml version="1.0"?><rss version="2.0"><channel><title>F</title>'
           b"<item><title>read</title><link>http://93.184.216.34/a</link></item>"
           b"</channel></rss>")

    class R:
        status_code, content, headers = 200, rss, {}

    async def fake_get(url, **kw):
        return R(), ""
    monkeypatch.setattr(net, "guarded_get", fake_get)
    out = await server.rss_read("http://93.184.216.34/feed")
    assert out["ok"] and "read_before" not in out["entries"][0]

    async def fake_read_feed(url, limit=10):
        return {"ok": True, "note": "", "feed_title": "t", "entries": [
            {"title": "Bread story", "link": "http://93.184.216.34/a",
             "published": "Wed, 02 Dec 2026 08:00:00 GMT", "summary": ""}]}
    monkeypatch.setattr(feeds, "read_feed", fake_read_feed)
    await server.hobby_add("bread")
    out = await server.hobby_corner()
    assert "read_before" not in out["hobbies"][0]["items"][0]
    assert (config.CACHE_DIR / "reads.json").read_bytes() == before   # untouched


@pytest.mark.parametrize("raw,on", [
    (None, True), ("", True), ("1", True), ("yes", True), ("on", True),
    ("0", False), ("false", False), ("FALSE", False), (" no ", False), ("Off", False),
])
def test_remember_reads_env_parsing(raw, on):
    assert config.remember_reads_from_env(raw) is on
