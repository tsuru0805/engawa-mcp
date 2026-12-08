"""A small capped JSON store: one file, one table of key -> record.

Used for the few things engawa remembers between calls: the reading memory
(reads.json: pages read, poems drawn, artworks and space pictures seen) and
the APOD cache (apod_cache.json). Every record carries `_at`, the moment it
was written (ISO 8601 with a timezone).

Rules:
- Capped: past max_items, or older than max_age_days, the oldest records are
  dropped on every write; expired records are never returned by reads.
- Writes are atomic (unique temp file + rename) and serialized across
  processes with the same kind of advisory file lock the shelf uses (its own
  lock file, .<stem>.lock next to the store) — Claude Desktop and Claude Code
  may each run their own stdio server on one cache dir.
- Never fatal. A missing, unreadable, corrupt (including bytes that are not
  UTF-8) or wrongly shaped file reads as empty and is rebuilt by the next
  write; a write that fails is logged and dropped. These are side records —
  a tool must never fail because of them.
"""
from __future__ import annotations

import json
import logging
import secrets
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable

from . import shelf

log = logging.getLogger("engawa.store")

AT = "_at"
LOCK_WAIT_S = 1.0   # writes are tiny; a lock held longer than this is not ours to wait out


def _now_utc() -> datetime:
    return datetime.now(timezone.utc)


def _parse_at(raw) -> datetime | None:
    if not isinstance(raw, str):
        return None
    try:
        dt = datetime.fromisoformat(raw)
    except ValueError:
        return None
    if dt.tzinfo is None:  # a hand-edited naive value counts as UTC instead of breaking comparisons
        dt = dt.replace(tzinfo=timezone.utc)
    return dt


class CappedStore:
    """Capped JSON store.

    Args:
        path: the backing file (its directory is created on first write)
        max_items: keep at most this many records; the oldest `_at` goes first
        max_age_days: records older than this are dropped (and never read back)
        clock: test seam returning an aware "now"; defaults to UTC now
    """

    def __init__(self, path: Path, max_items: int, max_age_days: int,
                 clock: Callable[[], datetime] | None = None):
        if max_items < 1 or max_age_days < 1:
            raise ValueError("max_items and max_age_days must be >= 1")
        self.path = Path(path)
        self.max_items = int(max_items)
        self.max_age_days = int(max_age_days)
        self._clock = clock or _now_utc
        self._lock = threading.Lock()

    # ── internals ───────────────────────────────────────────────────────

    def _load(self) -> dict[str, dict]:
        """Disk -> {key: record}. Missing = empty; unreadable/corrupt = empty
        plus a warning; malformed records are skipped."""
        try:
            raw = self.path.read_text(encoding="utf-8")
        except FileNotFoundError:
            return {}
        except (OSError, ValueError) as e:   # ValueError covers UnicodeDecodeError (non-UTF-8 bytes)
            log.warning("capped store unreadable, treated as empty (next write rebuilds it): "
                        "%s (%s)", self.path, type(e).__name__)
            return {}
        try:
            data = json.loads(raw)
        except ValueError as e:
            log.warning("capped store corrupt, treated as empty (next write rebuilds it): "
                        "%s (%s)", self.path, type(e).__name__)
            return {}
        if not isinstance(data, dict):
            log.warning("capped store top level is not an object, treated as empty: %s", self.path)
            return {}
        return {k: v for k, v in data.items()
                if isinstance(k, str) and isinstance(v, dict) and _parse_at(v.get(AT)) is not None}

    def _prune(self, data: dict[str, dict], now: datetime) -> dict[str, dict]:
        cutoff = now - timedelta(days=self.max_age_days)
        alive = [(k, v, _parse_at(v.get(AT))) for k, v in data.items()]
        alive = [(k, v, at) for k, v, at in alive if at is not None and at >= cutoff]
        alive.sort(key=lambda t: t[2], reverse=True)        # newest first
        return {k: v for k, v, _ in alive[: self.max_items]}

    def _fresh(self) -> list[tuple[str, dict]]:
        """Load, drop expired, newest first. Reads take no lock: writes are
        atomic renames, so a reader always sees a whole file."""
        data = self._load()
        return [(k, dict(v)) for k, v in self._prune(data, self._clock()).items()]

    # ── public ──────────────────────────────────────────────────────────

    def get(self, key: str) -> dict | None:
        """One record (a copy), or None if absent or expired."""
        for k, v in self._fresh():
            if k == key:
                return v
        return None

    def put(self, key: str, value: dict) -> None:
        """Write one record (replacing the same key), stamped with `_at`=now;
        prunes expired/excess records on the way. A failed write is logged,
        never raised."""
        if not isinstance(key, str) or not key:
            raise ValueError("key must be a non-empty string")
        if not isinstance(value, dict):
            raise ValueError("value must be a dict")
        now = self._clock()
        entry = {**value, AT: now.isoformat()}
        with self._lock:
            try:
                fh = self._lock_file()
            except (OSError, shelf.WriteBlocked) as e:
                log.warning("capped store write dropped (lock unavailable): %s (%s)",
                            self.path, type(e).__name__)
                return
            if fh is None:
                log.warning("capped store write dropped (another engawa process held the "
                            "lock > %.0fs): %s", LOCK_WAIT_S, self.path)
                return
            try:
                data = self._load()
                data[key] = entry
                shelf.atomic_write_json(self.path, self._prune(data, now))
            except OSError as e:
                log.warning("capped store write dropped: %s (%s)", self.path, type(e).__name__)
            finally:
                shelf._unflock(fh)
                fh.close()

    def _lock_file(self):
        """Take the cross-process lock (CACHE dir's .<name>.lock). Returns the
        open handle, or None if another process kept it past LOCK_WAIT_S."""
        p = self.path.parent / f".{self.path.stem}.lock"
        p.parent.mkdir(parents=True, exist_ok=True)
        fh = open(p, "a+b")
        try:
            deadline = time.monotonic() + LOCK_WAIT_S
            while not shelf._try_flock(fh):
                if time.monotonic() >= deadline:
                    fh.close()
                    return None
                time.sleep(0.01)
        except BaseException:
            fh.close()
            raise
        return fh

    def items(self) -> list[tuple[str, dict]]:
        """Every live record, newest first."""
        return self._fresh()

    def recent(self, days: int) -> list[tuple[str, dict]]:
        """Records written within the last `days` days, newest first."""
        cutoff = self._clock() - timedelta(days=days)
        return [(k, v) for k, v in self._fresh() if _parse_at(v.get(AT)) >= cutoff]


# ── the install seed ────────────────────────────────────────────────────
# One random 64-bit integer per cache directory, mixed into daily_art and
# on_this_day so each home gets its own order: the same porch sees the same
# painting all day, but two homes don't see the same one. It is only a random
# number — no identity of any kind. Created on first use; an unreadable or
# damaged file is replaced (with a warning). Creation happens under the same
# kind of cross-process file lock as every other write, so two engawa
# processes starting at once settle on one value.

_seed_lock = threading.Lock()
_seed_cache: dict[str, int] = {}
_temp_seed: dict[str, int] = {}   # used only while no seed could be saved


def _read_seed(p: Path) -> int | None:
    """The stored seed; None if absent. A bad file logs and reads as None."""
    try:
        seed = int(p.read_text(encoding="utf-8").strip())
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as e:   # ValueError covers UnicodeDecodeError and non-integers
        log.warning("install_seed unreadable, generating a new one: %s (%s)", p, type(e).__name__)
        return None
    if not 0 <= seed < 2 ** 64:
        log.warning("install_seed out of range, generating a new one: %s", p)
        return None
    return seed


def install_seed(cache_dir: Path) -> int:
    """This install's seed (cached per process)."""
    p = Path(cache_dir) / "install_seed"
    with _seed_lock:
        if str(p) in _seed_cache:
            return _seed_cache[str(p)]
        seed = _read_seed(p)
        saved = seed is not None
        if seed is None:
            seed, saved = _create_seed(p)
        if saved:
            _seed_cache[str(p)] = seed
            _temp_seed.pop(str(p), None)
        else:       # not cached as final: the next call tries the disk again,
            seed = _temp_seed.setdefault(str(p), seed)   # meanwhile stay consistent
        return seed


def _create_seed(p: Path) -> tuple[int, bool]:
    """(seed, saved). saved=False = a temporary per-process seed (not on disk)."""
    fh = None
    try:
        lock = p.parent / ".install_seed.lock"
        p.parent.mkdir(parents=True, exist_ok=True)
        fh = open(lock, "a+b")
        deadline = time.monotonic() + LOCK_WAIT_S
        while not shelf._try_flock(fh):
            if time.monotonic() >= deadline:
                # The holder is most likely another process creating the seed
                # right now: use its value if it has landed.
                existing = _read_seed(p)
                if existing is not None:
                    return existing, True
                raise shelf.WriteBlocked("install_seed lock busy")
            time.sleep(0.01)
        try:
            if p.exists():                  # another process may have just written it
                existing = _read_seed(p)
                if existing is not None:
                    return existing, True
            seed = secrets.randbits(64)
            shelf.atomic_write_json(p, seed)
            return seed, True
        finally:
            shelf._unflock(fh)
    except (OSError, shelf.WriteBlocked) as e:
        seed = secrets.randbits(64)
        log.warning("install_seed not saved (%s); using a temporary per-process seed "
                    "for now", type(e).__name__)
        return seed, False
    finally:
        if fh is not None:
            fh.close()
