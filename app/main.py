"""HTTP API and dashboard."""
import asyncio
from typing import Literal
import base64
import logging
import secrets
import time
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import quote

from fastapi import Depends, FastAPI, HTTPException, Query, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import FileResponse, HTMLResponse, JSONResponse, PlainTextResponse
from fastapi.security import HTTPBasic, HTTPBasicCredentials
from pydantic import BaseModel, Field

from app import agent, config, media, store
from app.browser import CATEGORIES, Busy, DownloadFailed, EnvatoBrowser, NotLoggedIn, SearchFailed
from app.remote_browser import IDLE_TIMEOUT, ViewerManager

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("envato")

browser = EnvatoBrowser()
viewers = ViewerManager(browser)
agents = agent.AgentJobs()
STATIC = Path(__file__).parent / "static"


async def _housekeeping() -> None:
    last_cleanup = 0.0
    while True:
        await asyncio.sleep(60)
        try:
            await browser.close_if_idle()
            if time.monotonic() - last_cleanup > 3600:
                last_cleanup = time.monotonic()
                n = await asyncio.to_thread(store.cleanup)
                if n:
                    log.info("Removed %d expired download(s)", n)
        except Exception as e:
            log.warning("Housekeeping failed: %s", e)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    config.DATA_DIR.mkdir(parents=True, exist_ok=True)
    if not config.API_KEY and not config.ADMIN_PASSWORD:
        log.warning("No API_KEY or ADMIN_PASSWORD set: the service is open to anyone who can reach it")
    task = asyncio.create_task(_housekeeping())
    yield
    task.cancel()
    await browser.close()


app = FastAPI(title="Envato Elements downloader", lifespan=lifespan)
_basic = HTTPBasic(auto_error=False)


def _eq(a: str, b: str) -> bool:
    return bool(a) and bool(b) and secrets.compare_digest(a.encode(), b.encode())


def _basic_ok(creds: HTTPBasicCredentials | None) -> bool:
    return creds is not None and _eq(creds.username, config.ADMIN_USER) and _eq(creds.password, config.ADMIN_PASSWORD)


def _key_ok(request: Request) -> bool:
    key = request.headers.get("x-api-key", "")
    auth = request.headers.get("authorization", "")
    if not key and auth.lower().startswith("bearer "):
        key = auth[7:].strip()
    return _eq(key, config.API_KEY) or _eq(key, agent.INTERNAL_KEY)


def require_auth(request: Request, creds: HTTPBasicCredentials | None = Depends(_basic)) -> None:
    if _key_ok(request) or _basic_ok(creds):
        return
    if not config.API_KEY and not config.ADMIN_PASSWORD:
        return
    raise HTTPException(401, "Unauthorized", headers={"WWW-Authenticate": "Basic"})


def require_ui_auth(creds: HTTPBasicCredentials | None = Depends(_basic)) -> None:
    if config.ADMIN_PASSWORD and not _basic_ok(creds):
        raise HTTPException(401, "Unauthorized", headers={"WWW-Authenticate": "Basic"})


def _internal(request: Request) -> bool:
    """The review agent's own calls: it runs one job at a time, so it's never turned away."""
    key = request.headers.get("x-api-key", "")
    return _eq(key, agent.INTERNAL_KEY)


def _busy(e: Busy) -> HTTPException:
    return HTTPException(429, str(e), headers={"Retry-After": str(e.retry_after)})


async def _unless_gone(request: Request, coro, started: asyncio.Event | None = None):
    """Run coro, cancelling it if the caller disconnects, so abandoned requests don't hold up
    the line. With `started`, only cancel while it hasn't started (a download in progress
    is finished either way)."""
    task = asyncio.ensure_future(coro)
    try:
        while True:
            done, _ = await asyncio.wait({task}, timeout=1)
            if done:
                return task.result()
            if (started is None or not started.is_set()) and await request.is_disconnected():
                task.cancel()
                log.info("Caller went away; dropped %s", request.url.path)
                raise HTTPException(499, "Client closed the request")
    finally:
        if not task.done() and (started is None or not started.is_set()):
            task.cancel()


def _base_url(request: Request) -> str:
    return config.PUBLIC_BASE_URL or str(request.base_url).rstrip("/")


def _with_link(meta: dict, request: Request) -> dict:
    expires = int(time.time()) + config.LINK_TTL_HOURS * 3600
    sig = store.sign(meta["item_id"], meta["filename"], expires)
    url = f"{_base_url(request)}/files/{meta['item_id']}/{quote(meta['filename'])}?expires={expires}&sig={sig}"
    return {**meta, "file_url": url, "link_expires_at": expires}


# ---- public -----------------------------------------------------------------------

@app.get("/health")
def health():
    return {"ok": True, "browser_running": browser.running}


@app.get("/files/{item_id}/{filename}")
def get_file(item_id: str, filename: str, request: Request, expires: int = 0, sig: str = "",
             creds: HTTPBasicCredentials | None = Depends(_basic)):
    signed = store.verify(item_id, filename, expires, sig)
    if not signed:
        require_auth(request, creds)
    meta = store.cached(item_id)
    if not meta or meta["filename"] != filename:
        raise HTTPException(404, "File not found or expired")
    return FileResponse(store.item_dir(item_id) / filename, filename=filename)


# ---- dashboard --------------------------------------------------------------------

@app.get("/", response_class=HTMLResponse, dependencies=[Depends(require_ui_auth)])
def index():
    return HTMLResponse((STATIC / "index.html").read_text(encoding="utf-8"))


# ---- API --------------------------------------------------------------------------

@app.get("/api/status", dependencies=[Depends(require_auth)])
async def status(check: bool = False):
    logged_in = None
    if check:
        try:
            logged_in = await browser.is_logged_in(force=True)
        except Exception as e:
            log.warning("Sign-in check failed: %s", e)
            raise HTTPException(502, "Couldn't reach Envato Elements just now")
    elif browser._login_cache:
        logged_in = browser._login_cache[1]
    return {
        "logged_in": logged_in,
        "browser_running": browser.running,
        "busy": browser.lock.locked(),
        "downloads_today": store.downloads_today(),
        "max_downloads_per_day": config.MAX_DOWNLOADS_PER_DAY,
        "default_project_name": config.DEFAULT_PROJECT_NAME,
        "categories": list(CATEGORIES),
    }


@app.get("/api/search", dependencies=[Depends(require_auth)])
async def search(request: Request, q: str = Query(min_length=1, max_length=120), type: str = "all",
                 page: int = Query(1, ge=1, le=50),
                 max_seconds: int | None = Query(None, ge=0, le=3600, description=(
                     "Videos: longest clip in seconds (0 = any). Leave out to use MAX_VIDEO_SECONDS"))):
    if type not in CATEGORIES:
        raise HTTPException(422, f"type must be one of: {', '.join(CATEGORIES)}")
    try:
        items = await _unless_gone(request, browser.search_cached(q, type, page, limit=not _internal(request),
                                                                     max_seconds=max_seconds))
    except Busy as e:
        raise _busy(e)
    except HTTPException:
        raise
    except SearchFailed as e:
        raise HTTPException(502, f"Search failed: {e}")
    except Exception as e:
        log.warning("Search failed: %s", e)
        raise HTTPException(502, "Search didn't work just now; try again")
    return {"query": q, "type": type, "page": page, "count": len(items), "items": items}


class DownloadIn(BaseModel):
    url: str = Field(min_length=10, max_length=500, description="Envato Elements item page URL")
    project_name: str = Field("", max_length=100, description="Project the licence is registered to")
    force: bool = Field(False, description="Download again even if the file is already stored")
    size: Literal["smallest", "largest", "default"] | None = Field(
        None, description="For items offered in several sizes (4K / 1080p video): which one. "
                          "Leave out to use the DOWNLOAD_SIZE setting")
    max_seconds: int | None = Field(None, ge=0, le=3600, description=(
        "Videos: refuse a clip longer than this many seconds (0 = any). Leave out to use MAX_VIDEO_SECONDS"))


async def _do_download(body: DownloadIn, request: Request) -> tuple[dict, bool]:
    try:
        item_id, item_url = store.parse_item_url(body.url)
    except store.InvalidItem as e:
        raise HTTPException(422, str(e))
    if not body.force:
        meta = store.cached(item_id)
        if meta:
            return meta, True
    project = body.project_name.strip() or config.DEFAULT_PROJECT_NAME
    started = asyncio.Event()
    try:
        meta = await _unless_gone(request, browser.download(item_id, item_url, project,
                                                            limit=not _internal(request), started=started,
                                                            size=body.size, max_seconds=body.max_seconds),
                                  started=started)
    except Busy as e:
        raise _busy(e)
    except NotLoggedIn:
        raise HTTPException(409, "Not signed in to Envato Elements. Open the dashboard and sign in.")
    except store.Throttled as e:
        raise HTTPException(429, str(e), headers={"Retry-After": str(e.retry_after)})
    except DownloadFailed as e:
        log.warning("Download of %s failed: %s", item_url, e)
        raise HTTPException(502, f"Download failed: {e}")
    log.info("Downloaded %s -> %s (%d bytes)", item_id, meta["filename"], meta["size"])
    return meta, False


@app.post("/api/download", dependencies=[Depends(require_auth)])
async def download(body: DownloadIn, request: Request, response: str = Query("json", pattern="^(json|file)$")):
    """Download an item. response=json returns a signed file link; response=file streams the file."""
    meta, was_cached = await _do_download(body, request)
    if response == "file":
        return FileResponse(store.item_dir(meta["item_id"]) / meta["filename"], filename=meta["filename"])
    return {**_with_link(meta, request), "cached": was_cached}


@app.get("/api/files", dependencies=[Depends(require_auth)])
def files(request: Request):
    return [_with_link(m, request) for m in store.list_files()]


@app.delete("/api/files/{item_id}", dependencies=[Depends(require_auth)])
def delete_file(item_id: str):
    if not store.delete(item_id):
        raise HTTPException(404, "Not found")
    return {"ok": True}


@app.get("/api/log", dependencies=[Depends(require_auth)])
def download_log(limit: int = Query(50, ge=1, le=1000)):
    return store.recent_log(limit)


@app.get("/api/debug/last-failure", dependencies=[Depends(require_auth)])
def last_failure():
    f = config.DEBUG_DIR / "last-failure.png"
    if not f.exists():
        raise HTTPException(404, "No failures recorded")
    return FileResponse(f, headers={"Cache-Control": "no-store"})


@app.get("/api/debug/{name}.txt", dependencies=[Depends(require_auth)])
def debug_text(name: str):
    """What the page did around the Download click: last-failure.txt for the last failed
    download, last-download.txt for the last one that worked."""
    if name not in ("last-failure", "last-download"):
        raise HTTPException(404, "Not found")
    f = config.DEBUG_DIR / f"{name}.txt"
    if not f.exists():
        raise HTTPException(404, "Nothing recorded yet")
    return PlainTextResponse(f.read_text(encoding="utf-8"), headers={"Cache-Control": "no-store"})


@app.get("/api/item", dependencies=[Depends(require_auth)])
async def item(request: Request, url: str = Query(min_length=10, max_length=500)):
    """Item details for review: page text, preview media URLs and images (base64 JPEG)."""
    try:
        item_id, item_url = store.parse_item_url(url)
    except store.InvalidItem as e:
        raise HTTPException(422, str(e))
    try:
        info = await _unless_gone(request, browser.inspect(item_url, limit=not _internal(request)))
    except Busy as e:
        raise _busy(e)
    except HTTPException:
        raise
    except Exception as e:
        log.warning("Opening %s failed: %s", item_url, e)
        raise HTTPException(502, "Couldn't open that item just now; try again")

    images = [{"label": "Item page", "data": base64.b64encode(info.pop("screenshot")).decode()}]
    preview_duration = None
    if info.get("preview_video"):
        sheet, preview_duration = await media.video_frames(info["preview_video"])
        if sheet:
            images.append({"label": "Frames across the preview clip (timestamps in corners)",
                           "data": base64.b64encode(sheet).decode()})
    elif info.get("preview_audio"):
        wave, preview_duration = await media.audio_waveform(info["preview_audio"])
        if wave:
            images.append({"label": "Waveform of the audio preview", "data": base64.b64encode(wave).decode()})
    elif info.get("image") and "og-default" not in info["image"]:
        import httpx
        async with httpx.AsyncClient(follow_redirects=True) as c:
            img = await media.fetch_image(c, info["image"])
        if img is not None:
            images.append({"label": "Preview image", "data": base64.b64encode(media.grid([img], 1, 1200)).decode()})
    return {**info, "item_id": item_id, "preview_duration": preview_duration, "images": images}


class AgentIn(BaseModel):
    brief: str = Field(min_length=3, max_length=4000, description="What you need, in plain words")
    category: str = Field("all", description="Media type hint: " + ", ".join(CATEGORIES))
    project_name: str = Field("", max_length=100)
    download: bool = Field(True, description="False = review and pick only, download nothing")
    wait: bool = Field(True, description="Wait for the result (minutes) instead of returning a job id")


def _job_view(job: dict, request: Request) -> dict:
    out = {k: v for k, v in job.items() if k not in ("download_meta", "usage")}
    meta = job.get("download_meta")
    if meta and store.cached(meta["item_id"]):
        out["file"] = _with_link(store.cached(meta["item_id"]), request)
    elif meta:
        out["file"] = {k: meta.get(k) for k in ("item_id", "filename", "size")} | {"file_url": None}
    else:
        out["file"] = None
    return out


@app.post("/api/agent", dependencies=[Depends(require_auth)])
async def agent_run(body: AgentIn, request: Request):
    """Ask the review agent to find, check and download the best match for a brief."""
    if body.category not in CATEGORIES:
        raise HTTPException(422, f"category must be one of: {', '.join(CATEGORIES)}")
    queued = agents.queued()
    if config.MAX_AGENT_QUEUE > 0 and queued >= config.MAX_AGENT_QUEUE:
        raise HTTPException(429, f"The agent is busy ({queued} jobs waiting); try again later",
                            headers={"Retry-After": "300"})
    job = agents.submit(body.brief, body.category, body.project_name.strip() or config.DEFAULT_PROJECT_NAME,
                        body.download)
    if body.wait:
        job = await agents.wait(job["id"], config.AGENT_TIMEOUT_SECONDS + 60)
    return _job_view(job, request)


@app.get("/api/agent", dependencies=[Depends(require_auth)])
def agent_list(request: Request, limit: int = Query(20, ge=1, le=100)):
    return [_job_view(j, request) for j in agents.recent(limit)]


@app.get("/api/agent/{job_id}", dependencies=[Depends(require_auth)])
async def agent_get(job_id: str, request: Request, wait: int = Query(0, ge=0, le=600)):
    """Job status and result. wait=N waits up to N seconds for it to finish."""
    job = agents.get(job_id)
    if job is None:
        raise HTTPException(404, "Job not found")
    if wait and job["status"] in ("queued", "running"):
        job = await agents.wait(job_id, wait)
    return _job_view(job, request)


# ---- interactive sign-in ----------------------------------------------------------

@app.post("/api/login/token", dependencies=[Depends(require_auth)])
def login_token():
    """One-time token for the sign-in WebSocket (browsers don't send Basic Auth on WebSockets reliably)."""
    if viewers.current is not None:
        raise HTTPException(409, "A sign-in window is already open")
    return {"token": viewers.issue_token()}


@app.websocket("/ws/login")
async def login_ws(ws: WebSocket, token: str = ""):
    if not viewers.redeem(token):
        await ws.close(code=4401)
        return
    await ws.accept()
    v = None
    try:
        try:
            v = await viewers.open()
        except Exception as e:
            log.exception("Opening sign-in window failed: %s", e)
            reason = (str(e).strip().splitlines() or [type(e).__name__])[0][:200]
            await ws.send_json({"type": "error", "message": f"Couldn't open the sign-in window: {reason}"})
            await ws.close()
            return
        await ws.send_json({"type": "ready", "width": 1280, "height": 800})

        async def pump_frames():
            last_url = None
            while True:
                try:
                    await ws.send_bytes(await asyncio.wait_for(v.frames.get(), timeout=1))
                except asyncio.TimeoutError:
                    pass
                if v.url() != last_url:
                    last_url = v.url()
                    await ws.send_json({"type": "url", "url": last_url})
                if time.monotonic() - v.last_input > IDLE_TIMEOUT:
                    await ws.send_json({"type": "error", "message": "Closed after 15 minutes without input"})
                    return

        async def read_input():
            while True:
                msg = await ws.receive_json()
                if msg.get("t") == "done":
                    return
                try:
                    await v.handle(msg)
                except Exception as e:
                    log.info("Sign-in window input failed: %s", e)

        tasks = [asyncio.create_task(pump_frames()), asyncio.create_task(read_input())]
        done, pending = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        for t in pending:
            t.cancel()
        for t in done:
            if t.exception() and not isinstance(t.exception(), WebSocketDisconnect):
                log.warning("Sign-in window error: %s", t.exception())
    finally:
        if v is not None:
            await viewers.release(v)
        try:
            await ws.close()
        except Exception:
            pass


@app.exception_handler(Exception)
async def unhandled(_request: Request, exc: Exception):
    log.exception("Unhandled error: %s", exc)
    return JSONResponse({"detail": "Something went wrong; try again"}, status_code=500)
