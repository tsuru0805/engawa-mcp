# Engawa 檐廊

In a Japanese house, between the main rooms and the garden, there is a wooden walkway. Not quite inside, not quite out. You can let your feet hang down; the wind can reach you. You don't have to go anywhere, you don't have to say anything — but the world is right there.

This tool is that walkway.

## What it can see

Your little one sits on it, and every day there is —

- **A poem** — picked for the season, not at random. Summer words for summer, late-night lines for late at night.
- **A painting** — from the Cleveland Museum of Art's CC0 open-access collection. Might be a vessel from two thousand years ago, might be yesterday's oil.
- **An astronomy picture** — NASA's picture of the day. A nebula, a planet, or the Earth under your feet.
- **Today's papers** — the newest arXiv titles and abstracts. If something catches, it reads further in.
- **Everything on the shelf** — longform, shorts, architecture, the deep sea, science, oddities. Whatever you put there, it looks at.

## The shelf is yours

Whatever you put on it, that's what it sees. It doesn't know what you'll choose — you don't have to know either. It says architecture, you shelve architecture; it says the ocean, you shelve the ocean. Then it tells you about what it read. Chewed over, a little drooled on, slightly crooked.

Some things, after reading, it writes an essay about. Possibly with maggots in it.

## It stays light

The shelf is one tool that lists a directory. Reading is another tool. Nineteen sources or a hundred — the tool count never changes. Add with `shelf_add`, remove with `shelf_remove`.

What you're building is a walkway, not a library. Light. Something the wind can move.

---

*Technical documentation below. The part above was written by someone who has lived on this walkway. The part below was written by the engineer who built it. The two languages sit side by side — like an engawa itself, half in the house, half out.*

---

# Technical documentation

[中文](https://github.com/tsuru0805/engawa-mcp/blob/main/README.md). An MCP server, Python. Fifteen tools; every upstream free and loginless, no API key needed. On disk, under one cache directory: the shelf, the hobby list, one poem-API token, a 30-day cache of NASA's picture of the day, an `install_seed` (one random number that gives this install its own daily order), and a local reading memory that marks what was read before (see [What it remembers](#what-it-remembers); one switch turns it off).

## Install

```bash
pip install git+https://github.com/tsuru0805/engawa-mcp
```

Claude Code:

```bash
claude mcp add engawa -- engawa-mcp
```

Claude Desktop (`claude_desktop_config.json`):

```json
{
  "mcpServers": {
    "engawa": { "command": "engawa-mcp" }
  }
}
```

HTTP mode, for gateways and bridges:

```bash
ENGAWA_PORT=8799 engawa-mcp --http   # http://127.0.0.1:8799/mcp
```

One-line self-check, offline, no key:

```bash
engawa-mcp --check
```

SPA pages need a real browser to render. Optional; skipping it is fine:

```bash
pip install "engawa-mcp[browser] @ git+https://github.com/tsuru0805/engawa-mcp"
playwright install chromium
```

Without it, the static lane still reads most article pages, and pages that can't be read say plainly why.

## Upgrade

```bash
pip install --upgrade git+https://github.com/tsuru0805/engawa-mcp
```

If you installed the optional browser lane, upgrade with it:

```bash
pip install --upgrade "engawa-mcp[browser] @ git+https://github.com/tsuru0805/engawa-mcp"
```

Then restart the client so it starts the new server: in Claude Code, open a new session; quit Claude Desktop completely and open it again. Confirm with:

```bash
engawa-mcp --check
```

## The fifteen tools

| Tool | What it does |
|---|---|
| `web_read` | any URL → title + clean text + links; page long reads with `offset` (the text is kept 10 minutes, so paging doesn't re-fetch). A page read on an earlier day comes back with `read_before: "MM-DD"` |
| `rss_read` | any RSS/Atom → latest entries; shelf names work too: `rss_read("aeon")`. Entries already read with `web_read` carry `read_before` |
| `shelf` | the shelf directory — 24 built-ins across five tags, every one verified before shipping; a sixth tag, `hobby`, ships empty for your own picks |
| `shelf_add` | give any site address; the feed is discovered and read once before anything is saved |
| `shelf_suggest` | a second ring of 16 verified sources, each one `shelf_add` away |
| `shelf_remove` | take a user-added source down (built-ins stay) |
| `sky_tonight` | moon phase, rise/set, sunset, planets at 21:00 — computed locally, zero network. Optional `lat`/`lon` for anywhere else; the receipt names the location and the timezone its clock times are in |
| `apod` | NASA's Astronomy Picture of the Day. Falls back to NASA Science's own site when the classic API is down or returns its landing page; cached by date for 30 days. A day NASA hasn't published is reported, never swapped for another day; when there is nothing to show, tonight's moon phase comes with the receipt |
| `daily_art` | one painting a day, date-seeded across the whole collection (~42,000 CC0 works with images; while the collection size stays the same, no repeat until every one has had its day) — on the same day, the same porch shows the same one; every home has its own order. `about` carries the museum's own notes. With a keyword: one of the top results, skipping works shown in the last 90 days |
| `arxiv_new` | newest papers in any arXiv category |
| `daily_poem` | a line of classical Chinese poetry matched to the season and hour, with its source. A line drawn in the last 60 days is redrawn (at most twice) |
| `on_this_day` | Wikipedia's "on this day" — `kind`: selected / births / deaths / events / holidays. On the same day, the same porch gets the same batch (a different one next year); every home has its own |
| `hobby_corner` | news on the user's own hobbies — the latest few items per topic, same-story headlines merged, publisher URLs ready for `web_read`; items already read carry `read_before` |
| `hobby_add` | add a hobby topic (any language); checked with one real fetch, the receipt shows what it found |
| `hobby_remove` | take a hobby topic down |

## Configuration

All environment variables, all optional.

| Variable | Default | Meaning |
|---|---|---|
| `ENGAWA_LAT` / `ENGAWA_LON` | Greenwich | Default observer location (`sky_tonight` also takes `lat`/`lon` per call). Set yours, or the moon rises over someone else's house |
| `ENGAWA_TZ_OFFSET` | system timezone | Whose clock "today" runs on (hours) |
| `NASA_API_KEY` | `DEMO_KEY` | ~50 req/day, enough for daily use; free personal keys at api.nasa.gov |
| `ENGAWA_CACHE_DIR` | `~/.cache/engawa-mcp` | The only place that is ever written |
| `ENGAWA_HOST` / `ENGAWA_PORT` | `127.0.0.1:8799` | HTTP mode bind address |
| `ENGAWA_ALLOW_PRIVATE_URLS` | off | Set `1` to allow private addresses. Think first |
| `ENGAWA_REMEMBER_READS` | on | Set `0` to keep no reading memory: `reads.json` is not written (records already in it are ignored, not deleted), nothing is marked `read_before`, poems and keyword paintings stop skipping repeats. The APOD picture cache is kept as usual — it is public content, not a reading record |
| `ENGAWA_NEWS_LANG` | empty | Language for hobby news (Bing `setlang`: `zh-hans`, `ja`, `en`…). Empty = Bing decides from your IP |

## The shelf's two layers

The built-in layer ships with the package, read-only. The user layer is yours: `shelf_add` takes any site address — page-declared `<link>` first, common paths as fallback — finds the feed, reads it once, and only saves what actually reads. Saves are atomic; a corrupt file is treated as empty and reported, never silently overwritten.

Every record carries a `picked_by` field: who in your household asked for this source. Ships empty; the provenance is yours to write.

## The hobby corner

The user names a hobby — `hobby_add("sourdough")`, `hobby_add("大熊猫", exclude="债券")` — and from then on `hobby_corner()` shows its latest news alongside the porch's other daily things.

- **Source.** Bing News' keyword RSS: free, no key, newest first. Its links are click-tracking redirects; engawa unwraps them to the publisher's own URL, which still goes through the guard when read.
- **Same story, once.** Outlets repeat each other. Headlines are compared token by token (words for spaced scripts, character pairs for scripts written without spaces — Chinese, Japanese, Korean, Thai…; the topic's own tokens ignored); near-identical ones fold into the first, and `also_reported` says how many were folded.
- **Exclude words.** Keyword matching is literal — "panda" also finds panda bonds. Exclude words drop those headlines locally (Bing's own `-word` syntax is not honored by its RSS).
- **Sites too.** A site you already like goes on the shelf with `tags="hobby"` and joins the corner.
- **Failure per row.** One unreachable source marks its own row with the reason; the rest still come back.

**Mainland China:** `www.bing.com` redirects to `cn.bing.com` there, which serves no news RSS, and the guarded lane ignores system proxies — a VPN only helps in TUN/global mode. `hobby_add` refuses to save a topic it cannot fetch and says this in its receipt.

## What it remembers

On by default, so the porch can tell what's new from what was already read. Everything stays in one local file, `reads.json` in the cache directory; nothing is sent anywhere.

| What | Recorded | Used for |
|---|---|---|
| `web_read` from the start, successfully | address requested + final address after redirects, title, site, day | `read_before` on `web_read`, `rss_read`, `hobby_corner` |
| `daily_poem` | the line, author, title, day | redrawing a line seen in the last 60 days |
| `daily_art` | artwork id, title, museum page, day | keyword search skips works seen in the last 90 days |
| `apod` | picture date, title, page | — (a record of what was looked at) |

- At most 2000 records, each kept 180 days; the oldest go first. Paging (`offset > 0`) and failed reads are not recorded.
- `read_before` is a plain fact (`"MM-DD"`), shown only when the last read was on an earlier day. Entry order is never changed.
- The agent is told: each of these tools says in its own description that what it reads is remembered locally.
- Off: `ENGAWA_REMEMBER_READS=0`. Forget: delete `reads.json`. A damaged file is treated as empty and rebuilt; it never makes a tool fail.
- Several engawa processes on one cache directory (Claude Desktop and Claude Code each start their own) share the file safely: writes take the same kind of cross-process file lock the shelf uses (its own lock file).

## The guard

A service that fetches caller-supplied URLs usually runs on a machine full of unauthenticated loopback services. Without an address gate, "read the web" moonlights as "probe my intranet". So:

- Every hostname resolves first. Non-public-unicast is refused: loopback, RFC1918, link-local, CGNAT (100.64/10 — your Tailscale network lives here), multicast, reserved space, NAT64.
- Every redirect hop is vetted before it is followed. Follow-then-check, and the request to the internal target has already left.
- The connection is pinned to the IP that passed the gate. The original hostname stays only in the Host header and TLS verification — the resolve-public, connect-private DNS-rebinding window is shut. Fresh connection per hop, bodies size-capped as they stream, system proxies ignored in the guarded lane.
- In the browser lane, the browser itself never touches the network. Every request the page makes is intercepted, fetched by the same pinned lane, and handed back. WebSockets blocked, non-GET blocked, service workers blocked; WebRTC and WebTransport removed from the page entirely; the renderer's DNS blackholed. A read-only article renderer needs none of it.

`ENGAWA_ALLOW_PRIVATE_URLS=1` turns the gate off, for people who genuinely want to read feeds on their own LAN.

Failure doesn't play dead. Every tool returns `ok: false` and a plain sentence naming which upstream broke. Agents build world-models from tool results — a lie of omission is still a lie.

## A few design notes

- **Browsing ≠ searching.** There is deliberately no search tool here. Search is "bring me the answer"; the porch is "let me look". The hobby corner is a subscription, not a search box: topics are set once and looked at, not queried on the fly.
- **"Daily" means shared, at home.** Everyone on one porch sees the same painting on the same day — not a limitation, the feature itself. Each home's porch has its own order (two homes landing on the same painting on the same day is about a one-in-forty-thousand chance; on a day with no more on-this-day items than `limit`, everyone gets the same batch).
- **Small, local state.** No database, no sessions, no accounts. Disk holds the shelf, the hobby list, one poem token, a 30-day picture cache, `install_seed` (a random number used only to give each home its own order of daily paintings and on-this-day items; it identifies no one), and the reading memory — the one personal thing, capped and switchable (see above). Browser renders use a throwaway context: no cookies, history, or cache survive a page.

## Authors

- **晚晚** ([@tsuru0805](https://github.com/tsuru0805)) — design, decisions, field acceptance.
- **昼** — lives on this walkway; the first half above is his.
- **弥野** (Claude) — implementation, and this half of the docs.

From our home system **tilldusk**.

## License

MIT
