import json
import time

import pytest

from app import config, store
from app.browser import filename_from_response, find_download_url, is_login_url


@pytest.mark.parametrize("url,item_id", [
    ("https://elements.envato.com/drone-flight-over-city-at-night-ABCD123", "ABCD123"),
    ("elements.envato.com/corporate-intro-XY7Z9QW/", "XY7Z9QW"),
    ("https://elements.envato.com/upbeat-corporate-music-L8KQ2VN?ref=x#y", "L8KQ2VN"),
])
def test_parse_item_url(url, item_id):
    got_id, canonical = store.parse_item_url(url)
    assert got_id == item_id
    assert canonical.startswith("https://elements.envato.com/") and canonical.endswith(item_id)


def test_parse_app_item_url():
    uid = "701e7424-c333-4c95-a48a-8430ef9c1fc1"
    got_id, canonical = store.parse_item_url(f"https://app.envato.com/search/stock-video/{uid}?itemType=stock-video&term=city")
    assert got_id == uid
    assert canonical == f"https://app.envato.com/search/stock-video/{uid}"
    assert store.item_dir(uid).name == uid
    # links on the all-categories results page carry an extra "all/" segment
    assert store.parse_item_url(f"https://app.envato.com/search/all/photos/{uid}?term=x") == \
        (uid, f"https://app.envato.com/search/photos/{uid}")


@pytest.mark.parametrize("url", [
    "https://app.envato.com/search?itemType=photos&term=city",
    "https://app.envato.com/search/photos/../../etc",
    "https://app.envato.com.evil.com/search/photos/701e7424-c333-4c95-a48a-8430ef9c1fc1",
    "https://evil.example.com/item-ABCD123",
    "https://elements.envato.com.evil.com/item-ABCD123",
    "https://elements.envato.com/stock-video",
    "",
])
def test_parse_item_url_rejects(url):
    with pytest.raises(store.InvalidItem):
        store.parse_item_url(url)


def test_safe_filename():
    assert store.safe_filename("../../etc/passwd") == "passwd"
    assert store.safe_filename("my clip (4K).mp4") == "my clip _4K_.mp4"
    assert store.safe_filename("") == "download"


def test_sign_and_verify():
    exp = int(time.time()) + 60
    sig = store.sign("ABC1234", "a.zip", exp)
    assert store.verify("ABC1234", "a.zip", exp, sig)
    assert not store.verify("ABC1234", "b.zip", exp, sig)
    assert not store.verify("ABC1234", "a.zip", exp + 1, sig)
    old = int(time.time()) - 1
    assert not store.verify("ABC1234", "a.zip", old, store.sign("ABC1234", "a.zip", old))


def test_quota(monkeypatch):
    monkeypatch.setattr(config, "MAX_DOWNLOADS_PER_DAY", 2)
    from datetime import datetime, timezone
    now = datetime.now(timezone.utc).isoformat(timespec="seconds")
    store.log_download({"at": "2020-01-01T00:00:00+00:00", "item_id": "OLD0001"})
    store.log_download({"at": now, "item_id": "A000001"})
    store.check_quota()
    store.log_download({"at": now, "item_id": "A000002"})
    assert store.downloads_today() == 2
    with pytest.raises(store.Throttled):
        store.check_quota()
    assert [e["item_id"] for e in store.recent_log(2)] == ["A000002", "A000001"]


def test_cached_and_cleanup(monkeypatch):
    d = store.item_dir("ABC1234")
    d.mkdir(parents=True)
    (d / "x.zip").write_bytes(b"data")
    store.save_meta({"item_id": "ABC1234", "filename": "x.zip", "downloaded_at": "2026-01-01"})
    assert store.cached("ABC1234")["filename"] == "x.zip"
    assert [m["item_id"] for m in store.list_files()] == ["ABC1234"]
    monkeypatch.setattr(config, "FILE_TTL_HOURS", 1)
    assert store.cleanup() == 0
    import os
    os.utime(d, (time.time() - 7200, time.time() - 7200))
    assert store.cleanup() == 1
    assert store.cached("ABC1234") is None


def test_find_download_url():
    body = {"data": {"attributes": {"downloadUrl": "https://cdn.example.com/f.zip?sig=1"}}}
    assert find_download_url(body) == "https://cdn.example.com/f.zip?sig=1"
    assert find_download_url({"data": [{"id": 1, "url": "https://x/y.mp4"}]}) == "https://x/y.mp4"
    assert find_download_url({"data": {"previewUrl": "https://x"}}) is None


def test_filename_from_response():
    assert filename_from_response({"content-disposition": 'attachment; filename="clip.mp4"'}, "https://x/a") == "clip.mp4"
    assert filename_from_response({"content-disposition": "attachment; filename*=UTF-8''my%20clip.zip"}, "https://x/a") == "my clip.zip"
    assert filename_from_response({}, "https://cdn.x/path/file%20name.zip?sig=1") == "file name.zip"


def test_is_login_url():
    assert is_login_url("https://account.envato.com/sign_in?to=elements")
    assert is_login_url("https://elements.envato.com/sign-in")
    assert not is_login_url("https://elements.envato.com/account/downloads")


def test_file_url_from_download_data():
    from app.browser import find_file_url_in_text
    body = ('[{"_1":2},"routes/download",{"_3":4},"downloadUrl",'
            '"https://envato-elements-downloads.s3.amazonaws.com/x/photo.jpg?X-Amz-Signature=abc\\u0026response-content-disposition=attachment",'
            '"https://app.envato.com/search/photos/x","https://browser-intake-datadoghq.com/api"]')
    url = find_file_url_in_text(body)
    assert url.startswith("https://envato-elements-downloads.s3.amazonaws.com/x/photo.jpg?X-Amz-Signature=abc&response")
    assert find_file_url_in_text('["https://app.envato.com/a","https://cdn.example.com/thumb.webp"]') is None


def test_option_megabytes():
    from app.browser import option_megabytes
    assert option_megabytes("4K (3840 x 2160 / 626 MB)") == 626
    assert option_megabytes("1080P (1920 x 1080 / 9.3 MB)") == 9.3
    assert option_megabytes("4K (3840 x 2160 / 1.2 GB)") == 1.2 * 1024
    assert option_megabytes("Download 4K") is None


def test_video_search_url_has_length_limit():
    from app.browser import EnvatoBrowser
    url = EnvatoBrowser._app_search_url("city skyline", "video", 1, 29)
    assert "itemType=stock-video" in url and "filter.min_media_length=0&filter.max_media_length=29" in url
    assert "media_length" not in EnvatoBrowser._app_search_url("city", "video", 1, 0)
    assert "media_length" not in EnvatoBrowser._app_search_url("city", "photos", 1, 29)
