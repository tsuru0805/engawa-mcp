"""The daily delights: daily_art, apod, daily_poem, on_this_day, sky_tonight —
with stubbed upstreams (no network)."""
import json
from datetime import date, datetime, timedelta, timezone

import httpx
import pytest

from engawa_mcp import config, net, reads, server, shelf, sky


@pytest.fixture(autouse=True)
def tmp_cache(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "CACHE_DIR", tmp_path)
    monkeypatch.setattr(config, "REMEMBER_READS", True)
    return tmp_path


def _reads_file(tmp_cache):
    p = tmp_cache / "reads.json"
    return json.loads(p.read_text(encoding="utf-8")) if p.exists() else {}


# ── daily_art ───────────────────────────────────────────────────────────

def _art(i, image=True, **extra):
    a = {"id": i, "title": f"Work {i}", "url": f"https://clevelandart.org/art/{i}",
         "creators": [{"description": "Someone"}], "creation_date": "1900",
         "technique": "oil", "images": {"web": {"url": f"https://cdn.example/{i}.jpg"}}
         if image else None}
    a.update(extra)
    return a


def test_art_seq_400_days_distinct():
    total = 41905
    d0 = date(2026, 1, 1)
    seqs = {server._art_seq(d0 + timedelta(days=k), total) for k in range(400)}
    assert len(seqs) == 400
    assert all(0 <= s < total for s in seqs)
    assert server._art_seq(d0, total) == server._art_seq(d0, total)


def _collection(total, imageless=()):
    """Fake Cleveland API over `total` works; ids = index."""
    calls = []

    async def fake_get_json(url, params=None, headers=None, timeout=15.0):
        p = dict(params)
        calls.append(p)
        skip, limit = int(p.get("skip", 0)), int(p["limit"])
        data = [_art(i, image=i not in imageless) for i in range(skip, min(skip + limit, total))]
        return {"info": {"total": total}, "data": data}, ""
    return fake_get_json, calls


def test_art_seq_install_seed_per_home():
    """Each home has its own order: same seed + same day = same index,
    different seeds on one day differ, and every seed still goes 400 days
    without a repeat."""
    d0 = date(2026, 12, 8)
    assert server._art_seq(d0, 41905, 7) == server._art_seq(d0, 41905, 7)
    assert len({server._art_seq(d0, 41905, s) for s in (0, 1, 2 ** 63 + 5, 123456789)}) == 4
    for seed in (0, 2 ** 64 - 1):
        assert len({server._art_seq(d0 + timedelta(days=k), 41905, seed)
                    for k in range(400)}) == 400


async def test_daily_art_differs_between_homes_same_day(monkeypatch):
    """Constructed case: two seeds, the same day, the same collection -> a
    different piece of the day, and a different keyword pick."""
    fake, _ = _collection(1000)
    monkeypatch.setattr(net, "get_json", fake)
    monkeypatch.setattr(config, "REMEMBER_READS", False)
    monkeypatch.setattr(server, "_install_seed", lambda: 0)
    a = await server.daily_art()
    monkeypatch.setattr(net, "get_json", _search({0: list(range(10))}))
    ak = await server.daily_art("moon")
    monkeypatch.setattr(server, "_install_seed", lambda: 1)
    bk = await server.daily_art("moon")
    monkeypatch.setattr(net, "get_json", fake)
    b = await server.daily_art()
    assert a["title"] != b["title"] and ak["title"] != bk["title"]


def test_install_seed_created_once_reused_and_healed(tmp_cache, caplog):
    from engawa_mcp import store
    store._seed_cache.clear()
    a = store.install_seed(tmp_cache)
    p = tmp_cache / "install_seed"
    assert 0 <= a < 2 ** 64 and int(p.read_text(encoding="utf-8")) == a
    store._seed_cache.clear()
    assert store.install_seed(tmp_cache) == a                  # read back, not regenerated
    p.write_bytes(b"\xff not a number")
    store._seed_cache.clear()
    b = store.install_seed(tmp_cache)
    assert int(p.read_text(encoding="utf-8")) == b and "install_seed" in caplog.text
    store._seed_cache.clear()


def test_install_seed_lock_timeout_reads_file_then_falls_back(tmp_cache, monkeypatch, caplog):
    """Lock held past the wait: use the seed the holder has written if it is
    there; only otherwise a temporary per-process seed (warned, not cached
    as final, stable until the disk has one)."""
    from engawa_mcp import store
    monkeypatch.setattr(store, "LOCK_WAIT_S", 0.05)
    monkeypatch.setattr(store.shelf, "_try_flock", lambda fh: False)
    store._seed_cache.clear()
    store._temp_seed.clear()
    p = tmp_cache / "install_seed"
    calls = {"n": 0}
    real_read = store._read_seed

    def read_seed_lands_late(path):
        # first read (before taking the lock) finds nothing; the holder writes
        # its seed while we wait; the read after the timeout finds it
        calls["n"] += 1
        if calls["n"] == 2:
            path.write_text("424242")
        return real_read(path)
    monkeypatch.setattr(store, "_read_seed", read_seed_lands_late)
    assert store.install_seed(tmp_cache) == 424242
    monkeypatch.setattr(store, "_read_seed", real_read)

    store._seed_cache.clear()
    p.unlink()
    t1 = store.install_seed(tmp_cache)
    t2 = store.install_seed(tmp_cache)
    assert t1 == t2 and not p.exists() and "temporary" in caplog.text
    p.write_text("7")                                   # the holder finally saved one
    assert store.install_seed(tmp_cache) == 7
    store._seed_cache.clear()
    store._temp_seed.clear()


def test_install_seed_two_processes_agree(tmp_cache):
    """Two OS processes starting at once on one cache dir settle on one seed."""
    import subprocess
    import sys
    code = ("import sys; from engawa_mcp import store; "
            "print(store.install_seed(sys.argv[1]))")
    procs = [subprocess.Popen([sys.executable, "-c", code, str(tmp_cache)],
                              stdout=subprocess.PIPE, text=True) for _ in range(4)]
    outs = {p.communicate(timeout=60)[0].strip() for p in procs}
    assert len(outs) == 1 and outs.pop() == (tmp_cache / "install_seed").read_text(encoding="utf-8").strip()


async def test_daily_art_today_uses_total_and_skip(monkeypatch):
    fake, calls = _collection(41905)
    monkeypatch.setattr(net, "get_json", fake)
    out = await server.daily_art()
    today = datetime.now(config.local_tz()).date()
    seq = server._art_seq(today, 41905, server._install_seed())
    assert calls[0]["limit"] == "1"                          # probe for the total
    assert calls[1]["skip"] == str(seq) and calls[1]["limit"] == "5"
    assert out["ok"] is True and out["title"] == f"Work {seq}"
    again = await server.daily_art()
    assert again["title"] == out["title"]                    # same day, same work
    rec = _reads_file(config.CACHE_DIR)
    assert rec[f"art:{seq}"]["kind"] == "art"


async def test_daily_art_skips_imageless_and_wraps(monkeypatch):
    total = 10
    today = datetime.now(config.local_tz()).date()
    seq = server._art_seq(today, total, server._install_seed())
    # make every work from seq to the end image-less, so the pick must wrap
    fake, calls = _collection(total, imageless=set(range(seq, total)))
    monkeypatch.setattr(net, "get_json", fake)
    out = await server.daily_art()
    if seq + 5 > total:
        assert calls[-1]["skip"] == "0"                     # wrapped to the start
        assert out["ok"] is True and out["title"] == "Work 0"
    else:
        assert out["ok"] is False and "image" in out["note"]


async def test_daily_art_five_without_image(monkeypatch):
    fake, _ = _collection(41905, imageless=set(range(41905)))
    monkeypatch.setattr(net, "get_json", fake)
    out = await server.daily_art()
    assert out["ok"] is False and "has an image" in out["note"]


def test_daily_art_about_strips_html_and_truncates():
    a = _art(1, did_you_know="<p>Painted <b>at night</b>.</p>", description="<i>Oil</i> sketch.")
    assert server._art_about(a) == "Painted at night. Oil sketch."
    long = _art(2, description="word " * 400)
    about = server._art_about(long)
    assert len(about) == 600 and about.endswith("…") and "<" not in about


def _search(results_per_page: dict):
    """Keyword search stub: page index (skip/10) -> list of ids."""
    async def fake_get_json(url, params=None, headers=None, timeout=15.0):
        p = dict(params)
        page = int(p.get("skip", 0)) // 10
        return {"data": [_art(i) for i in results_per_page.get(page, [])]}, ""
    return fake_get_json


async def test_daily_art_keyword_skips_recently_seen(monkeypatch):
    monkeypatch.setattr(net, "get_json", _search({0: list(range(10)), 1: list(range(10, 20))}))
    first = await server.daily_art("moon")
    second = await server.daily_art("moon")
    assert first["ok"] and second["ok"] and first["title"] != second["title"]
    seen = {k for k in _reads_file(config.CACHE_DIR) if k.startswith("art:")}
    assert len(seen) == 2


async def test_daily_art_keyword_all_seen_turns_page_then_says_so(monkeypatch):
    monkeypatch.setattr(net, "get_json", _search({0: list(range(10)), 1: [10]}))
    st = reads.store()
    for i in range(10):
        reads.put(st, f"art:{i}", {"kind": "art", "id": i})
    out = await server.daily_art("moon")
    assert out["title"] == "Work 10"                        # found on the next page
    reads.put(st, "art:10", {"kind": "art", "id": 10})
    out = await server.daily_art("moon")
    assert out["ok"] is True and "were shown in the last 90 days" in out["note"]


async def test_daily_art_keyword_memory_off_picks_by_date(monkeypatch):
    monkeypatch.setattr(config, "REMEMBER_READS", False)
    monkeypatch.setattr(net, "get_json", _search({0: list(range(10))}))
    a = await server.daily_art("moon")
    b = await server.daily_art("moon")
    today = datetime.now(config.local_tz()).date()
    assert a["title"] == b["title"] == f"Work {(today.toordinal() + server._install_seed()) % 10}"
    assert not (config.CACHE_DIR / "reads.json").exists()


# ── apod ────────────────────────────────────────────────────────────────

def _wp_post(day: date, title="Deep Andromeda", video=False):
    mon = server._APOD_MONTHS[day.month - 1]
    media = ('<iframe src="https://www.youtube.com/embed/x"></iframe>' if video else
             '<a href="https://assets.science.nasa.gov/content/dam/science/cds/apod/apod/'
             f'{day.year}/{mon}/pic.jpg"><img src="https://assets.science.nasa.gov/dynamicimage/'
             f'assets/science/cds/apod/apod/{day.year}/{mon}/pic.jpg?w=1824"></a>')
    return {
        "date": f"{day.isoformat()}T00:05:00",
        "slug": f"apod-{day.year}-{mon}-{day.day}-{title.lower().replace(' ', '-')}",
        "link": f"https://science.nasa.gov/image-article/apod-{day.year}-{mon}-{day.day}/",
        "title": {"rendered": f"APOD: {day.year} {mon.title()} {day.day} &#8211; {title}"},
        "content": {"rendered": f"<div>{media}<p><strong>Explanation:</strong> What are those "
                                "clouds? Nobody <a href='#'>knows</a>.</p><p><strong>Tomorrow"
                                "&#8217;s Picture:</strong> More</p><p>Date December 7, 2026 "
                                "Credit NASA</p></div>"},
    }


def _nasa(old=None, new=None):
    """Router for server._apod_http. old/new: callables(params) -> httpx.Response."""
    calls = []

    async def fake(url, params, timeout):
        calls.append((url, dict(params)))
        if url == server._APOD_API:
            return old(params) if old else httpx.Response(503)
        return new(params) if new else httpx.Response(503)
    return fake, calls


def test_apod_parse_post_shapes():
    d = date(2026, 12, 7)
    rec = server._apod_parse_post(_wp_post(d))
    assert rec["title"] == "Deep Andromeda" and rec["date"] == "2026-12-07"
    assert rec["explanation"] == "What are those clouds? Nobody knows."
    assert rec["media_type"] == "image" and "/cds/apod/" in rec["url"]
    assert rec["hdurl"].endswith("/pic.jpg") and rec["page_url"].startswith("https://science")
    assert server._apod_parse_post(_wp_post(d, video=True))["media_type"] == "video"
    assert server._apod_parse_post({"slug": "something-else"}) is None
    bad = _wp_post(d)
    bad["content"]["rendered"] = "<p>no explanation, no image</p>"
    assert server._apod_parse_post(bad) is None


_HERO = '<p class="p-md margin-0 media-detail-hero__description">'


def _with_expl(paragraph: str, after: str = "") -> dict:
    """A post whose explanation paragraph has the real page structure."""
    post = _wp_post(date(2026, 12, 7))
    head = post["content"]["rendered"].split("<p><strong>Explanation")[0]
    post["content"]["rendered"] = head + _HERO + paragraph + "</p>" + after + "</div>"
    return post


@pytest.mark.parametrize("paragraph,after,want_end", [
    # the endings of three real pages, 2026-12-08 (offline fixtures of the
    # science.nasa.gov image-article structure)
    ('<strong>Explanation:</strong> Some of the lighter clouds around the disk, though, likely '
     'result from stars <a href="x">actually associated</a> with Andromeda.<br/><br/>'
     '<strong>Tomorrow’s Picture:</strong> Roman Sees<br/><br/> ',
     '<p>Date December 7, 2026</p><p>Credit Image Credit: Kayali</p>',
     "stars actually associated with Andromeda."),
    ('<strong>Explanation:</strong> How do stars form? To help, <a href="x">NASA</a>‘s new '
     'telescope will discover multitudes of <a href="y">universe</a>-calibrating '
     '<a href="z">supernovas</a>.<br/><br/><strong>Tomorrow:</strong> Gaia planets\t\t',
     "", "multitudes of universe-calibrating supernovas."),
    ('<strong>Explanation:</strong> colorful <a href="a">nights</a> <a href="b">of</a> '
     '<a href="c">auroras</a> over Earth are likely to increase.<br/><br/> Follow APOD: '
     '<a href="d">Through the Free NASA App</a> <br/> ',
     '<p>Date March 14, 2015</p><p>Credit Image Credit: NASA, Bill Ingalls</p>',
     "colorful nights of auroras over Earth are likely to increase."),
])
def test_apod_explanation_cut_by_page_structure(paragraph, after, want_end):
    """The explanation is the <p> holding the Explanation <strong>, up to the
    next <strong> starting with Tomorrow; the date/credit paragraphs never
    get in; inline tags add no spaces ("NASA‘s", "universe-calibrating")."""
    rec = server._apod_parse_post(_with_expl(paragraph, after))
    assert rec is not None and rec["explanation"].endswith(want_end), rec
    for junk in ("Tomorrow", "Roman Sees", "Gaia", "Date", "Credit", "Follow APOD",
                 " ‘s", " -calibrating", " ."):
        assert junk not in rec["explanation"]
    if "NASA</a>‘s" in paragraph:
        assert "NASA‘s new telescope" in rec["explanation"]


@pytest.mark.parametrize("body,must_keep", [
    ("The rover sent an update. Its launch date December 25, 2021 was a holiday.",
     "launch date December 25, 2021 was a holiday."),
    ("Look east before dawn tomorrow: Venus and Jupiter rise together.",
     "tomorrow: Venus and Jupiter rise together."),
    ("Data credit & copyright belong to the survey team, who share it freely.",
     "credit & copyright belong to the survey team, who share it freely."),
])
def test_apod_explanation_prose_not_cut(body, must_keep):
    """Review counterexamples: prose with a lowercase date / "tomorrow:" /
    "credit & copyright" is never cut — on the structure path and on the
    plain-text fallback alike."""
    rec = server._apod_parse_post(_with_expl(
        f"<strong>Explanation:</strong> {body}<br/><strong>Tomorrow:</strong> More"))
    assert rec["explanation"] == body
    post = _wp_post(date(2026, 12, 7))
    head = post["content"]["rendered"].split("<p><strong>Explanation")[0]
    post["content"]["rendered"] = (head + f"<div>Explanation: {body}</div>"
                                   "<div>Tomorrow: More</div></div>")
    rec = server._apod_parse_post(post)            # no <p><strong> structure -> fallback
    assert rec["explanation"].endswith(must_keep) and "More" not in rec["explanation"]


def test_html_text_inline_vs_block():
    from bs4 import BeautifulSoup
    soup = BeautifulSoup('<p><a>NASA</a>‘s <a>universe</a>-calibrating <b>stars</b>.</p>'
                         '<p>Next</p>one<br/>two', "html.parser")
    assert server._html_text(soup) == "NASA‘s universe-calibrating stars. Next one two"


async def test_apod_old_503_falls_to_new_source_and_caches(monkeypatch):
    d = date(2026, 12, 7)
    fake, calls = _nasa(new=lambda p: httpx.Response(200, json=[_wp_post(d)]))
    monkeypatch.setattr(server, "_apod_http", fake)
    out = await server.apod("2026-12-07")
    assert out["ok"] and out["source"] == "science.nasa.gov" and out["title"] == "Deep Andromeda"
    cache = json.loads((config.CACHE_DIR / "apod_cache.json").read_text(encoding="utf-8"))
    assert "2026-12-07" in cache
    n = len(calls)
    again = await server.apod("2026-12-07")                  # served from the cache
    assert again["title"] == "Deep Andromeda" and len(calls) == n
    assert _reads_file(config.CACHE_DIR)["apod:2026-12-07"]["kind"] == "apod"


async def test_apod_old_nasa_science_title_rejected(monkeypatch):
    d = date(2026, 12, 7)
    fake, _ = _nasa(old=lambda p: httpx.Response(200, json={"title": "NASA Science",
                                                              "date": "2026-12-07"}),
                    new=lambda p: httpx.Response(200, json=[_wp_post(d)]))
    monkeypatch.setattr(server, "_apod_http", fake)
    out = await server.apod("2026-12-07")
    assert out["source"] == "science.nasa.gov" and out["title"] == "Deep Andromeda"


async def test_apod_old_api_good_used_as_is(monkeypatch):
    fake, calls = _nasa(old=lambda p: httpx.Response(200, json={
        "title": "Real", "date": "2026-12-07", "explanation": "x", "url": "u",
        "media_type": "image"}))
    monkeypatch.setattr(server, "_apod_http", fake)
    out = await server.apod("2026-12-07")
    assert out["ok"] and out["title"] == "Real" and out["source"] == "api.nasa.gov"
    assert all(u == server._APOD_API for u, _ in calls)


async def test_apod_old_api_without_date_not_cached(monkeypatch):
    fake, _ = _nasa(old=lambda p: httpx.Response(200, json={"title": "No Date", "url": "u",
                                                              "explanation": "x"}))
    monkeypatch.setattr(server, "_apod_http", fake)
    out = await server.apod()
    assert out["ok"] and out["title"] == "No Date"
    assert not (config.CACHE_DIR / "apod_cache.json").exists()


async def test_apod_both_down_returns_latest_cached(monkeypatch):
    for d in ("2026-12-05", "2026-12-06"):
        server._apod_store().put(d, {"title": f"T{d}", "date": d, "explanation": "x",
                                     "url": "u", "media_type": "image"})
    fake, _ = _nasa()
    monkeypatch.setattr(server, "_apod_http", fake)
    out = await server.apod()
    assert out["ok"] is True and out["stale"] is True and out["date"] == "2026-12-06"
    assert "2026-12-06" in out["note"] and "HTTP 503" in out["note"]


async def test_apod_date_not_found_no_substitute_and_moon(monkeypatch):
    server._apod_store().put("2026-12-06", {"title": "Other day", "date": "2026-12-06"})
    fake, _ = _nasa(new=lambda p: httpx.Response(200, json=[]))
    monkeypatch.setattr(server, "_apod_http", fake)
    out = await server.apod("2026-12-08")
    assert out["ok"] is False and "no picture for that day" in out["note"]
    assert "title" not in out                                    # no other day substituted
    assert set(out["moon_tonight"]) == {"phase", "illumination"}


async def test_apod_4xx_reason_and_moon_when_nothing_cached(monkeypatch):
    fake, _ = _nasa(
        old=lambda p: httpx.Response(429, json={"error": {"code": "OVER_RATE_LIMIT",
                                                          "message": "rate limit exceeded"}}),
        new=lambda p: httpx.Response(503))
    monkeypatch.setattr(server, "_apod_http", fake)
    out = await server.apod()
    assert out["ok"] is False and "HTTP 429 (rate limit exceeded)" in out["note"]
    assert out["moon_tonight"]["phase"] in sky.PHASE_NAMES
    assert out["moon_tonight"]["illumination"].endswith("%")


# ── daily_poem ──────────────────────────────────────────────────────────

def _poem_body(line, author="李白"):
    return {"status": "success", "data": {"content": line, "origin": {
        "title": "静夜思", "dynasty": "唐代", "author": author, "content": ["a", "b"]}}}


def _jinrishici(monkeypatch, sentences: list, token_answers=None):
    """Mock Jinrishici: /token hands out t1, t2, …; /sentence answers from the list
    (dict = JSON body, str = raw text)."""
    state = {"tokens": 0, "sent": [], "seen_tokens": []}
    answers = iter(sentences)

    def handler(request):
        if request.url.path == "/token":
            state["tokens"] += 1
            return httpx.Response(200, json={"status": "success", "data": f"t{state['tokens']}"})
        state["seen_tokens"].append(request.headers.get("x-user-token"))
        ans = next(answers)
        if isinstance(ans, str):
            return httpx.Response(200, text=ans)
        return httpx.Response(200, json=ans)

    real = httpx.AsyncClient
    monkeypatch.setattr(server.httpx, "AsyncClient",
                        lambda **kw: real(transport=httpx.MockTransport(handler), **kw))
    return state


async def test_poem_token_self_heal(monkeypatch):
    state = _jinrishici(monkeypatch, [{"status": "error", "errMessage": "bad token"},
                                      _poem_body("床前明月光")])
    out = await server.daily_poem()
    assert out["ok"] is True and out["sentence"] == "床前明月光"
    assert state["seen_tokens"] == ["t1", "t2"]                # dropped t1, fetched t2
    cached = json.loads((config.CACHE_DIR / "jinrishici_token.json").read_text(encoding="utf-8"))
    assert cached["token"] == "t2"


@pytest.mark.parametrize("bad", ["<html>oops</html>", ["a", "list"], {"status": "success"}])
async def test_poem_body_not_object_no_crash(monkeypatch, bad):
    _jinrishici(monkeypatch, [bad, bad])
    out = await server.daily_poem()
    assert out["ok"] is False and "jinrishici" in out["note"]


async def test_poem_redraws_a_recent_repeat(monkeypatch):
    _jinrishici(monkeypatch, [_poem_body("床前明月光"), _poem_body("床前明月光"),
                              _poem_body("疑是地上霜")])
    first = await server.daily_poem()
    second = await server.daily_poem()
    assert first["sentence"] == "床前明月光" and second["sentence"] == "疑是地上霜"
    keys = {k for k in _reads_file(config.CACHE_DIR) if k.startswith("poem:")}
    assert keys == {"poem:床前明月光", "poem:疑是地上霜"}


async def test_poem_redraw_at_most_twice_then_gives_the_repeat(monkeypatch):
    reads.put(reads.store(), "poem:床前明月光", {"kind": "poem", "sentence": "床前明月光"})
    state = _jinrishici(monkeypatch, [_poem_body("床前明月光")] * 3)
    out = await server.daily_poem()
    assert out["ok"] is True and out["sentence"] == "床前明月光"
    assert len(state["seen_tokens"]) == 3                      # 1 draw + 2 redraws


async def test_poem_memory_off_no_dedup(monkeypatch):
    monkeypatch.setattr(config, "REMEMBER_READS", False)
    state = _jinrishici(monkeypatch, [_poem_body("床前明月光")] * 2)
    await server.daily_poem()
    out = await server.daily_poem()
    assert out["sentence"] == "床前明月光" and len(state["seen_tokens"]) == 2
    assert not (config.CACHE_DIR / "reads.json").exists()


# ── on_this_day ─────────────────────────────────────────────────────────

def test_otd_pick_seeded_by_year():
    items = [{"year": i, "text": str(i)} for i in range(40)]
    a = server._otd_pick(items, 8, date(2026, 12, 8), "selected", "en")
    b = server._otd_pick(items, 8, date(2026, 12, 8), "selected", "en")
    c = server._otd_pick(items, 8, date(2027, 12, 8), "selected", "en")
    assert a == b and a != c and len(a) == 8
    assert [x["year"] for x in a] == sorted(x["year"] for x in a)   # keeps API order
    assert server._otd_pick(items[:3], 8, date(2026, 12, 8), "selected", "en") == items[:3]
    d = date(2026, 12, 8)
    assert (server._otd_pick(items, 8, d, "selected", "en", 1)
            == server._otd_pick(items, 8, d, "selected", "en", 1))       # same home, same day
    assert (server._otd_pick(items, 8, d, "selected", "en", 1)
            != server._otd_pick(items, 8, d, "selected", "en", 2))       # each home its own batch


@pytest.mark.parametrize("kind", ["selected", "births", "deaths", "events", "holidays"])
async def test_on_this_day_kind(monkeypatch, kind):
    seen = {}

    async def fake_get_json(url, params=None, headers=None, timeout=15.0):
        seen["url"] = url
        return {kind: [{"year": 1900 + i, "text": f"t{i}"} for i in range(30)]}, ""
    monkeypatch.setattr(net, "get_json", fake_get_json)
    out = await server.on_this_day(kind=kind, limit=5)
    assert f"/onthisday/{kind}/" in seen["url"]
    assert out["ok"] and out["kind"] == kind and len(out["events"]) == 5


async def test_on_this_day_bad_kind():
    out = await server.on_this_day(kind="gossip")
    assert out["ok"] is False and "kind must be one of" in out["note"]


# ── sky_tonight ─────────────────────────────────────────────────────────

def test_sky_location_and_timezone(monkeypatch):
    monkeypatch.setattr(config, "local_tz", lambda: timezone(timedelta(hours=9)))
    d = date(2026, 12, 18)
    sapporo = sky.compute(d, 43.0618, 141.3545)
    tokyo = sky.compute(d, 35.6762, 139.6503)
    assert sapporo["location"] == "43.0618,141.3545" and sapporo["timezone"] == "UTC+09:00"
    assert sapporo["moonrise"] != tokyo["moonrise"] or sapporo["sunset"] != tokyo["sunset"]
    assert sky.compute(d)["location"].endswith("(default)")
    monkeypatch.setattr(config, "local_tz", lambda: timezone(timedelta(hours=-5, minutes=-30)))
    assert sky.compute(d)["timezone"] == "UTC-05:30"


@pytest.mark.parametrize("kw", [{"lat": 43.0}, {"lon": 141.0}, {"lat": 91.0, "lon": 0.0},
                                {"lat": 0.0, "lon": 181.0}, {"lat": float("nan"), "lon": 0.0}])
async def test_sky_tonight_bad_coords(kw):
    out = await server.sky_tonight(**kw)
    assert out["ok"] is False and ("lat" in out["note"])


async def test_sky_tonight_with_coords():
    out = await server.sky_tonight("2026-12-18", lat=43.0618, lon=141.3545)
    assert out["ok"] is True and out["location"] == "43.0618,141.3545"


# ── shelf_suggest: on_shelf after normalization ─────────────────────────

async def test_shelf_suggest_on_shelf_normalized():
    name, entry = next(iter(shelf.SUGGEST.items()))
    u = httpx.URL(entry["url"])
    path = u.path.rstrip("/") if u.path.endswith("/") else u.path + "/"
    variant = f"{u.scheme}://{u.host.upper()}{path}"     # same feed, different spelling
    assert variant != entry["url"]
    shelf.user_save({"mine": {"url": variant, "tags": [], "title": "x", "note": "",
                              "picked_by": ""}})
    out = await server.shelf_suggest()
    row = next(e for e in out["entries"] if e["name"] == name)
    assert row["on_shelf"] is True
