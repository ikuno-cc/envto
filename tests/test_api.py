import base64
from datetime import datetime, timezone

import pytest
from fastapi.testclient import TestClient

from app import config, main, store
from app.browser import DownloadFailed, NotLoggedIn


class FakeBrowser:
    def __init__(self):
        self.calls = []
        self.error = None
        self.running = False
        self._login_cache = None
        import asyncio
        self.lock = asyncio.Lock()

    async def download(self, item_id, item_url, project_name, limit=True, started=None, size=None, max_seconds=None):
        if started is not None:
            started.set()
        self.calls.append((item_id, item_url, project_name))
        if self.error:
            raise self.error
        d = store.item_dir(item_id)
        d.mkdir(parents=True, exist_ok=True)
        (d / "clip.mp4").write_bytes(b"video-bytes")
        meta = {"item_id": item_id, "item_url": item_url, "filename": "clip.mp4", "size": 11,
                "project_name": project_name, "downloaded_at": datetime.now(timezone.utc).isoformat()}
        store.save_meta(meta)
        return meta

    async def search(self, q, category, page, limit=True, max_seconds=None):
        return [{"id": "ABC1234", "url": "https://elements.envato.com/x-ABC1234", "title": q, "thumbnail": None}]

    async def search_cached(self, q, category, page, limit=True, max_seconds=None):
        if self.error:
            raise self.error
        return await self.search(q, category, page, limit)

    async def is_logged_in(self, force=False):
        return True

    async def close(self):
        pass

    async def close_if_idle(self):
        pass


@pytest.fixture
def fake(monkeypatch):
    fb = FakeBrowser()
    monkeypatch.setattr(main, "browser", fb)
    return fb


@pytest.fixture
def client(fake):
    with TestClient(main.app) as c:
        yield c


URL = "https://elements.envato.com/drone-flight-ABCD123"


def test_download_json_then_cached(client, fake):
    r = client.post("/api/download", json={"url": URL, "project_name": "Promo"})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["filename"] == "clip.mp4" and body["cached"] is False
    assert fake.calls == [("ABCD123", URL, "Promo")]
    # the signed link works without auth
    path = body["file_url"].split("testserver", 1)[1]
    f = client.get(path)
    assert f.status_code == 200 and f.content == b"video-bytes"
    # second call is served from disk
    r2 = client.post("/api/download", json={"url": URL})
    assert r2.json()["cached"] is True and len(fake.calls) == 1
    # force downloads again, with the default project name
    client.post("/api/download", json={"url": URL, "force": True})
    assert fake.calls[-1][2] == config.DEFAULT_PROJECT_NAME


def test_download_stream_file(client):
    r = client.post("/api/download?response=file", json={"url": URL})
    assert r.status_code == 200 and r.content == b"video-bytes"
    assert "clip.mp4" in r.headers["content-disposition"]


@pytest.mark.parametrize("err,code", [
    (NotLoggedIn(), 409),
    (store.Throttled("limit", 60), 429),
    (DownloadFailed("no button"), 502),
])
def test_download_errors(client, fake, err, code):
    fake.error = err
    r = client.post("/api/download", json={"url": URL})
    assert r.status_code == code


def test_invalid_url(client):
    assert client.post("/api/download", json={"url": "https://example.com/abc-ABCD123"}).status_code == 422


def test_bad_signature_needs_auth(client, monkeypatch):
    client.post("/api/download", json={"url": URL})
    monkeypatch.setattr(config, "API_KEY", "k" * 20)
    assert client.get("/files/ABCD123/clip.mp4?expires=9999999999&sig=bad").status_code == 401
    assert client.get("/files/ABCD123/clip.mp4", headers={"X-API-Key": "k" * 20}).status_code == 200


def test_auth(client, monkeypatch):
    monkeypatch.setattr(config, "API_KEY", "secret-key-123")
    monkeypatch.setattr(config, "ADMIN_PASSWORD", "pw")
    assert client.get("/api/status").status_code == 401
    assert client.get("/api/status", headers={"X-API-Key": "secret-key-123"}).status_code == 200
    assert client.get("/api/status", headers={"Authorization": "Bearer secret-key-123"}).status_code == 200
    basic = base64.b64encode(b"admin:pw").decode()
    assert client.get("/api/status", headers={"Authorization": f"Basic {basic}"}).status_code == 200
    assert client.get("/").status_code == 401
    assert client.get("/", headers={"Authorization": f"Basic {basic}"}).status_code == 200
    assert client.get("/health").status_code == 200


def test_search(client):
    r = client.get("/api/search", params={"q": "drone", "type": "video"})
    assert r.status_code == 200 and r.json()["items"][0]["id"] == "ABC1234"
    assert client.get("/api/search", params={"q": "drone", "type": "nope"}).status_code == 422


def test_files_list_and_delete(client):
    client.post("/api/download", json={"url": URL})
    files = client.get("/api/files").json()
    assert files[0]["item_id"] == "ABCD123" and "sig=" in files[0]["file_url"]
    assert client.delete("/api/files/ABCD123").status_code == 200
    assert client.get("/api/files").json() == []
    assert client.delete("/api/files/..").status_code == 404


def test_busy_returns_429_with_retry_after(client, fake):
    from app.browser import Busy
    fake.error = Busy(10, 120)
    r = client.get("/api/search", params={"q": "city"}, headers={"X-API-Key": config.API_KEY} if config.API_KEY else {})
    assert r.status_code == 429
    assert r.headers["retry-after"] == "120"
    assert "busy" in r.json()["detail"]
