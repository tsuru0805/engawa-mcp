"""Every test gets its own cache dir: tools now write side records (the
reading memory, the APOD cache) and must never touch the real
~/.cache/engawa-mcp. Files with their own tmp_cache fixture override this."""
import pytest

from engawa_mcp import config


@pytest.fixture(autouse=True)
def _isolated_cache_dir(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "CACHE_DIR", tmp_path / "engawa-cache")
    monkeypatch.setattr(config, "REMEMBER_READS", True)
