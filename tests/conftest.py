import pytest

from app import config, store


@pytest.fixture(autouse=True)
def tmp_data(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "DATA_DIR", tmp_path)
    monkeypatch.setattr(config, "FILES_DIR", tmp_path / "files")
    monkeypatch.setattr(config, "PROFILE_DIR", tmp_path / "profile")
    monkeypatch.setattr(config, "STATE_FILE", tmp_path / "state.json")
    monkeypatch.setattr(config, "DEBUG_DIR", tmp_path / "debug")
    monkeypatch.setattr(config, "LOG_FILE", tmp_path / "downloads.jsonl")
    monkeypatch.setattr(config, "ADMIN_PASSWORD", "")
    monkeypatch.setattr(config, "API_KEY", "")
    monkeypatch.setattr(config, "MIN_SECONDS_BETWEEN_DOWNLOADS", 0)
    monkeypatch.setattr(store, "_secret", None)
    monkeypatch.setattr(store, "_last_download", 0.0)
    yield tmp_path
