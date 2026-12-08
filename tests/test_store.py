"""CappedStore: caps, expiry, atomic writes, and never failing a tool."""
import json
from datetime import datetime, timedelta, timezone

import pytest

from engawa_mcp import store as store_mod
from engawa_mcp.store import CappedStore


class Clock:
    def __init__(self):
        self.now = datetime(2026, 12, 8, 12, 0, tzinfo=timezone.utc)

    def __call__(self):
        return self.now


def test_put_get_roundtrip_and_at_stamp(tmp_path):
    clk = Clock()
    st = CappedStore(tmp_path / "s.json", 10, 30, clock=clk)
    st.put("a", {"x": 1})
    got = st.get("a")
    assert got["x"] == 1 and got["_at"] == clk.now.isoformat()
    assert st.get("missing") is None


def test_max_items_drops_oldest(tmp_path):
    clk = Clock()
    st = CappedStore(tmp_path / "s.json", 3, 30, clock=clk)
    for i in range(5):
        clk.now += timedelta(minutes=1)
        st.put(f"k{i}", {"i": i})
    assert [k for k, _ in st.items()] == ["k4", "k3", "k2"]
    assert len(json.loads((tmp_path / "s.json").read_text(encoding="utf-8"))) == 3


def test_expired_records_not_read_and_pruned_on_write(tmp_path):
    clk = Clock()
    st = CappedStore(tmp_path / "s.json", 10, 30, clock=clk)
    st.put("old", {})
    clk.now += timedelta(days=31)
    assert st.get("old") is None and st.items() == []
    st.put("new", {})
    assert set(json.loads((tmp_path / "s.json").read_text(encoding="utf-8"))) == {"new"}


def test_recent_window(tmp_path):
    clk = Clock()
    st = CappedStore(tmp_path / "s.json", 10, 180, clock=clk)
    st.put("a", {})
    clk.now += timedelta(days=61)
    st.put("b", {})
    assert [k for k, _ in st.recent(60)] == ["b"]
    assert [k for k, _ in st.recent(90)] == ["b", "a"]


@pytest.mark.parametrize("content", [b"{not json", b"[1, 2]", b"\xff\xfe\x00garbage",
                                     b'{"a": {"no_at": 1}, "b": "str"}'])
def test_bad_file_reads_empty_and_next_write_rebuilds(tmp_path, content):
    p = tmp_path / "s.json"
    p.write_bytes(content)
    st = CappedStore(p, 10, 30)
    assert st.items() == [] and st.get("a") is None      # never raises
    st.put("a", {"ok": 1})
    assert st.get("a")["ok"] == 1
    assert set(json.loads(p.read_text(encoding="utf-8"))) == {"a"}


def test_unreadable_path_never_raises(tmp_path):
    p = tmp_path / "dir_not_file"
    p.mkdir()
    st = CappedStore(p, 10, 30)
    assert st.items() == []
    st.put("a", {})          # write fails -> logged, not raised


def test_write_dropped_when_another_process_holds_the_lock(tmp_path, monkeypatch):
    monkeypatch.setattr(store_mod, "LOCK_WAIT_S", 0.05)
    monkeypatch.setattr(store_mod.shelf, "_try_flock", lambda fh: False)
    st = CappedStore(tmp_path / "s.json", 10, 30)
    st.put("a", {})
    assert not (tmp_path / "s.json").exists()


def test_no_temp_files_left(tmp_path):
    st = CappedStore(tmp_path / "s.json", 10, 30)
    for i in range(3):
        st.put(str(i), {})
    assert sorted(p.name for p in tmp_path.iterdir() if not p.name.startswith(".s.lock")) \
        == ["s.json"]


def test_bad_arguments():
    with pytest.raises(ValueError):
        CappedStore("x.json", 0, 1)
    st = CappedStore("/nonexistent-dir/x.json", 1, 1)
    with pytest.raises(ValueError):
        st.put("", {})
    with pytest.raises(ValueError):
        st.put("k", "not a dict")
