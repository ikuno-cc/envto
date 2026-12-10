"""Downloaded files, signed links, the download log and pacing."""
import hashlib
import hmac
import json
import re
import secrets
import shutil
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlparse

from app import config

ITEM_URL_RE = re.compile(r"-([A-Z0-9]{6,10})/?$")
# Envato's newer app (app.envato.com, where signed-in accounts are sent) names items by UUID.
APP_ITEM_URL_RE = re.compile(r"^/search/(?:all/)?([a-z0-9-]+)/([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})/?$")
ITEM_ID_RE = re.compile(r"^([A-Z0-9]{6,10}|[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})$")
SAFE_NAME_RE = re.compile(r"[^A-Za-z0-9._ -]+")


class InvalidItem(ValueError):
    pass


def parse_item_url(url: str) -> tuple[str, str]:
    """Return (item_id, canonical_url) for an Envato Elements item URL (classic site or app.envato.com)."""
    url = (url or "").strip()
    if not url.startswith(("http://", "https://")):
        url = "https://" + url
    p = urlparse(url)
    host = (p.hostname or "").lower()
    if host == "app.envato.com":
        m = APP_ITEM_URL_RE.match(p.path)
        if not m:
            raise InvalidItem("Couldn't find an item ID in that URL; paste the item's page URL")
        return m.group(2), f"https://app.envato.com/search/{m.group(1)}/{m.group(2)}"
    if host not in ("elements.envato.com", "www.elements.envato.com"):
        raise InvalidItem("Not an Envato Elements URL")
    path = p.path.rstrip("/")
    m = ITEM_URL_RE.search(path)
    if not m:
        raise InvalidItem("Couldn't find an item ID in that URL; paste the item's page URL")
    return m.group(1), f"{config.ENVATO_BASE}{path}"


def safe_filename(name: str) -> str:
    name = SAFE_NAME_RE.sub("_", Path(name or "").name).strip(" .")
    return name[:180] or "download"


# ---- signing secret ---------------------------------------------------------------

_secret: bytes | None = None


def _signing_key() -> bytes:
    global _secret
    if _secret is None:
        f = config.DATA_DIR / "link-secret"
        if not f.exists():
            f.parent.mkdir(parents=True, exist_ok=True)
            f.write_text(secrets.token_hex(32))
        _secret = f.read_text().strip().encode()
    return _secret


def sign(item_id: str, filename: str, expires: int) -> str:
    msg = f"{item_id}/{filename}:{expires}".encode()
    return hmac.new(_signing_key(), msg, hashlib.sha256).hexdigest()[:40]


def verify(item_id: str, filename: str, expires: int, sig: str) -> bool:
    return expires > time.time() and hmac.compare_digest(sign(item_id, filename, expires), sig or "")


# ---- files ------------------------------------------------------------------------

def item_dir(item_id: str) -> Path:
    if not ITEM_ID_RE.match(item_id or ""):
        raise InvalidItem("Invalid item ID")
    return config.FILES_DIR / item_id


def cached(item_id: str) -> dict | None:
    """Metadata of a previously downloaded file that is still on disk."""
    try:
        meta = json.loads((item_dir(item_id) / "meta.json").read_text())
    except (OSError, ValueError):
        return None
    if not (item_dir(item_id) / meta.get("filename", "\0")).is_file():
        return None
    return meta


def save_meta(meta: dict) -> None:
    (item_dir(meta["item_id"]) / "meta.json").write_text(json.dumps(meta, indent=2))


def list_files() -> list[dict]:
    out = []
    if config.FILES_DIR.exists():
        for d in config.FILES_DIR.iterdir():
            meta = cached(d.name) if d.is_dir() else None
            if meta:
                out.append(meta)
    return sorted(out, key=lambda m: m.get("downloaded_at", ""), reverse=True)


def delete(item_id: str) -> bool:
    try:
        d = item_dir(item_id)
    except InvalidItem:
        return False
    if not d.is_dir():
        return False
    shutil.rmtree(d, ignore_errors=True)
    return True


def cleanup() -> int:
    """Delete files older than FILE_TTL_HOURS. Returns how many items were removed."""
    if config.FILE_TTL_HOURS <= 0 or not config.FILES_DIR.exists():
        return 0
    cutoff = time.time() - config.FILE_TTL_HOURS * 3600
    removed = 0
    for d in config.FILES_DIR.iterdir():
        if d.is_dir() and d.stat().st_mtime < cutoff:
            shutil.rmtree(d, ignore_errors=True)
            removed += 1
    return removed


# ---- download log and pacing ------------------------------------------------------

_lock = threading.Lock()
_last_download = 0.0


def log_download(entry: dict) -> None:
    config.LOG_FILE.parent.mkdir(parents=True, exist_ok=True)
    with _lock, config.LOG_FILE.open("a", encoding="utf-8") as f:
        f.write(json.dumps(entry) + "\n")


def downloads_today() -> int:
    today = datetime.now(timezone.utc).date().isoformat()
    try:
        with config.LOG_FILE.open(encoding="utf-8") as f:
            return sum(1 for line in f if f'"at": "{today}' in line)
    except FileNotFoundError:
        return 0


def recent_log(limit: int = 50) -> list[dict]:
    try:
        lines = config.LOG_FILE.read_text(encoding="utf-8").splitlines()[-limit:]
    except FileNotFoundError:
        return []
    out = []
    for line in reversed(lines):
        try:
            out.append(json.loads(line))
        except ValueError:
            pass
    return out


class Throttled(Exception):
    def __init__(self, message: str, retry_after: int):
        super().__init__(message)
        self.retry_after = retry_after


def check_quota() -> None:
    if config.MAX_DOWNLOADS_PER_DAY and downloads_today() >= config.MAX_DOWNLOADS_PER_DAY:
        raise Throttled("Today's download limit has been reached", 3600)


def wait_seconds() -> float:
    """Seconds to wait before the next download may start."""
    return max(0.0, _last_download + config.MIN_SECONDS_BETWEEN_DOWNLOADS - time.monotonic())


def mark_download_started() -> None:
    global _last_download
    _last_download = time.monotonic()
