"""Interactive sign-in: a tab of the server's browser, streamed to the UI.

The tab lives in the same persistent context as downloads, so once you sign in here the
session is used straight away. It's created on the server, so cookies are bound to the
server's IP and browser, which a login made on your own PC wouldn't be.
"""
import asyncio
import base64
import logging
import secrets
import time

from app import config
from app.browser import EnvatoBrowser

log = logging.getLogger("envato")

VIEWPORT ={"width": 1280, "height": 800}
IDLE_TIMEOUT = 15 * 60
TOKEN_TTL = 60
START_URL = f"{config.ENVATO_BASE}/sign-in"


class Viewer:
    def __init__(self, browser: EnvatoBrowser) -> None:
        self.browser = browser
        self.page = None
        self.cdp = None
        self.frames: asyncio.Queue[bytes] = asyncio.Queue(maxsize=2)
        self.last_input = time.monotonic()
        self._counted = False

    async def start(self) -> None:
        await self.browser.ensure_started()
        self.browser.viewers += 1
        self._counted = True
        try:
            try:
                self.page = await self.browser.context.new_page()
            except Exception as e:
                # The browser died since it was started (crash, OOM...): start a fresh one.
                log.warning("Opening a tab failed (%s); restarting the browser", e)
                await self.browser.restart()
                self.page = await self.browser.context.new_page()
            ctx = self.browser.context
            await self.page.set_viewport_size(VIEWPORT)
            self.cdp = await ctx.new_cdp_session(self.page)
            self.cdp.on("Page.screencastFrame", self._on_frame)
            await self.cdp.send("Page.startScreencast", {
                "format": "jpeg", "quality": 60, "maxWidth": VIEWPORT["width"], "maxHeight": VIEWPORT["height"]})
            try:
                await self.page.goto(START_URL, wait_until="domcontentloaded", timeout=60000)
            except Exception as e:
                # The tab is open and streaming; a slow or stuck page load shouldn't close it.
                log.warning("Loading the sign-in page failed: %s", e)
        except Exception:
            await self.close()
            raise

    def _on_frame(self, params: dict) -> None:
        data = base64.b64decode(params["data"])
        if self.frames.full():  # the viewer only needs the latest frame
            self.frames.get_nowait()
        self.frames.put_nowait(data)
        asyncio.ensure_future(self._ack(params["sessionId"]))

    async def _ack(self, session_id: int) -> None:
        try:
            await self.cdp.send("Page.screencastFrameAck", {"sessionId": session_id})
        except Exception:
            pass

    async def handle(self, msg: dict) -> None:
        self.last_input = time.monotonic()
        self.browser.last_used = time.monotonic()
        page, t = self.page, msg.get("t")
        if t == "mouse":
            x, y = float(msg["x"]), float(msg["y"])
            button = msg.get("button", "left")
            if msg["action"] == "move":
                await page.mouse.move(x, y)
            elif msg["action"] == "down":
                await page.mouse.move(x, y)
                await page.mouse.down(button=button)
            elif msg["action"] == "up":
                await page.mouse.move(x, y)
                await page.mouse.up(button=button)
        elif t == "wheel":
            await page.mouse.move(float(msg["x"]), float(msg["y"]))
            await page.mouse.wheel(float(msg.get("dx", 0)), float(msg.get("dy", 0)))
        elif t == "key":
            await page.keyboard.press(str(msg["key"]))
        elif t == "text":
            await page.keyboard.insert_text(str(msg["text"]))
        elif t == "goto":
            url = str(msg["url"]).strip()
            if not url.startswith(("http://", "https://")):
                url = "https://" + url
            await page.goto(url, wait_until="domcontentloaded")
        elif t == "back":
            await page.go_back(wait_until="domcontentloaded")
        elif t == "reload":
            await page.reload(wait_until="domcontentloaded")

    def url(self) -> str:
        return self.page.url if self.page else ""

    async def close(self) -> None:
        if self.cdp is not None:
            try:
                await self.cdp.send("Page.stopScreencast")
            except Exception:
                pass
            self.cdp = None
        if self.page is not None:
            try:
                await self.page.close()
            except Exception:
                pass
            self.page = None
        if self._counted:
            self._counted = False
            self.browser.viewers -= 1
        await self.browser.save_state()
        self.browser.forget_login_status()


class ViewerManager:
    """One viewer at a time, opened with a one-time WebSocket token."""

    def __init__(self, browser: EnvatoBrowser) -> None:
        self.browser = browser
        self.current: Viewer | None = None
        self._tokens: dict[str, float] = {}
        self._lock = asyncio.Lock()

    def issue_token(self) -> str:
        now = time.monotonic()
        self._tokens = {k: v for k, v in self._tokens.items() if v > now}
        token = secrets.token_urlsafe(24)
        self._tokens[token] = now + TOKEN_TTL
        return token

    def redeem(self, token: str) -> bool:
        exp = self._tokens.pop(token or "", None)
        return bool(exp and exp > time.monotonic())

    async def open(self) -> Viewer:
        async with self._lock:
            if self.current is not None:
                raise RuntimeError("A sign-in window is already open")
            v = Viewer(self.browser)
            await v.start()
            self.current = v
            return v

    async def release(self, v: Viewer) -> None:
        async with self._lock:
            if self.current is v:
                self.current = None
        await v.close()
