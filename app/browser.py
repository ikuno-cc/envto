"""The logged-in Envato Elements browser.

One persistent Chromium profile (Scrapling's AsyncStealthySession) holds the account
session. Searches and downloads open their own tab in it, one at a time. The interactive
login viewer (remote_browser.py) opens a tab in the same context, so signing in there
is immediately visible to downloads.

Envato has no public download API for Elements, so downloads drive the site the way a
person does: open the item page, click Download, name the project in the licence
dialog, and catch the file the browser receives.
"""
import asyncio
import logging
import re
import time
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote, quote_plus, unquote, urlparse

import httpx

from app import config, store

log = logging.getLogger("envato")

CONFIRM_BTN_RE = re.compile(r"(add|licen[cs]e|create)\b.*\bdownload|^\s*download\s*$|^\s*add\s*(&|and)?\s*download", re.I)
LOGIN_HOSTS = ("account.envato.com",)
APP_BASE = "https://app.envato.com"

# Search categories: the API value maps to the site's path segment.
CATEGORIES = {
    "all": "all-items",
    "video": "stock-video",
    "video-templates": "video-templates",
    "music": "audio",
    "sound-effects": "sound-effects",
    "photos": "photos",
    "graphics": "graphics",
    "graphic-templates": "graphic-templates",
    "presentation-templates": "presentation-templates",
    "fonts": "fonts",
    "3d": "3d",
    "web-templates": "web-templates",
}

SEARCH_JS = r"""
() => {
  const re = /^https:\/\/elements\.envato\.com\/(?:[a-z]{2}\/)?[a-z0-9-]+-([A-Z0-9]{6,10})\/?(?:[?#].*)?$/;
  const firstSrc = srcset => (srcset || '').split(',').map(s => s.trim().split(' ')[0]).filter(Boolean).pop() || null;
  const seen = new Map();
  for (const a of document.querySelectorAll('a[href]')) {
    const m = a.href.match(re);
    if (!m) continue;
    const id = m[1];
    // The link is usually an empty overlay; the picture sits beside it in the card.
    let card = a, media = null;
    for (let i = 0; i < 6 && card && !media; i++) {
      media = card.querySelector('img, video[poster]');
      if (!media) card = card.parentElement;
    }
    let thumb = null;
    if (media && media.tagName === 'IMG') thumb = media.currentSrc || media.getAttribute('src') || firstSrc(media.getAttribute('srcset'));
    else if (media) thumb = media.getAttribute('poster');
    const preview = card && card.querySelector('video[src]');
    const title = (a.getAttribute('aria-label') || a.textContent || (media && media.alt) || '').trim().replace(/\s+/g, ' ');
    const prev = seen.get(id) || {};
    seen.set(id, {
      id,
      url: a.href.split(/[?#]/)[0],
      title: prev.title || title,
      thumbnail: prev.thumbnail || thumb || null,
      preview: prev.preview || (preview && preview.getAttribute('src')) || null,
    });
  }
  // Envato's newer app (signed-in accounts are redirected there): cards link to
  // /search/<type>/<uuid> and carry the title in data attributes.
  const appRe = /^https:\/\/app\.envato\.com\/search\/(?:all\/)?([a-z0-9-]+)\/([0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12})\/?(?:[?#].*)?$/;
  // On a category search, cards marked as search results are the results; other rows
  // (recommendations, recently viewed) are not. The all-categories page marks none.
  let appLinks = [...document.querySelectorAll('a[href*="/search/"]')];
  const marked = document.querySelectorAll('a[data-analytics-context-detail="search-results"]');
  if (marked.length) {
    const ids = new Set([...marked].map(a => a.getAttribute('data-analytics-item_id')));
    appLinks = appLinks.filter(a => { const m = a.href.match(appRe); return m && ids.has(m[2]); });
  }
  for (const a of appLinks) {
    const m = a.href.match(appRe);
    if (!m || seen.has(m[2])) continue;
    const card = a.parentElement && a.parentElement.parentElement || a;
    const img = a.querySelector('img') || card.querySelector('img');
    const video = card.querySelector('video');
    const caption = (card.innerText || '').trim().split('\n')[0].replace(/^\d+:\d+\s*•\s*/, '');
    seen.set(m[2], {
      id: m[2],
      url: `https://app.envato.com/search/${m[1]}/${m[2]}`,
      title: a.getAttribute('data-analytics-item_title') || caption || '',
      thumbnail: img ? (img.currentSrc || img.getAttribute('src') || firstSrc(img.getAttribute('srcset'))) : null,
      preview: video ? (video.currentSrc || video.getAttribute('src') || null) : null,
    });
  }
  return [...seen.values()];
}
"""

# Marks the item's own Download button with data-envdl-pick. Related items further down the
# page have icon-only "Download" buttons too, so buttons inside a small card that links to a
# different item are skipped, and a labelled button nearest the top wins.
PICK_DOWNLOAD_JS = r"""
(itemId) => {
  document.querySelectorAll('[data-envdl-pick]').forEach(x => x.removeAttribute('data-envdl-pick'));
  // Classic item links end in -<ID>; the newer app's are /search/<type>/<uuid>.
  const isItemLink = a => /-[A-Z0-9]{6,10}\/?$/.test(a.pathname) || /^\/search\/(all\/)?[a-z0-9-]+\/[0-9a-f-]{36}\/?$/.test(a.pathname);
  const cands = [];
  for (const e of document.querySelectorAll('button, a, [role="button"]')) {
    const text = (e.innerText || '').trim();
    const label = text || (e.getAttribute('aria-label') || '').trim();
    const tid = e.getAttribute('data-testid') || '';
    if (!/^download\b/i.test(label) && !/download/i.test(tid)) continue;
    if (/preview|subscribe|unlimited/i.test(label + ' ' + tid)) continue;
    const r = e.getBoundingClientRect();
    if (r.width < 1 || r.height < 1) continue;
    let other = false;
    for (let c = e.parentElement; c && c !== document.body; c = c.parentElement) {
      if (c.getBoundingClientRect().height > 400) break;
      const links = [...c.querySelectorAll('a[href]')].filter(isItemLink);
      const own = a => { const p = a.pathname.replace(/\/$/, ''); return p.endsWith('-' + itemId) || p.endsWith('/' + itemId); };
      if (links.some(a => !own(a))) { other = true; break; }
      if (links.length) break;
    }
    if (other) continue;
    // The newer app labels the item's own button with its size or quality ("Download 591MB", "Download 4K").
    const sized = /^download\s+([\d.,]+\s*[KMGT]?B|\d+K|HD|SD)\b/i.test(text);
    cands.push({ e, y: r.top + window.scrollY, labelled: text.length > 0, sized });
  }
  cands.sort((a, b) => (b.sized - a.sized) || (b.labelled - a.labelled) || (a.y - b.y));
  if (!cands.length) {
    return { found: false, subscribe: !!document.querySelector('[data-testid="subscribe-cta-button"]') };
  }
  cands[0].e.setAttribute('data-envdl-pick', '1');
  return { found: true, count: cands.length };
}
"""


# The small arrow beside the picked Download button that opens the list of sizes
# (4K / 1080p...) on the newer app; marked data-envdl-menu.
MENU_TOGGLE_JS = r"""
() => {
  document.querySelectorAll('[data-envdl-menu]').forEach(x => x.removeAttribute('data-envdl-menu'));
  const main = document.querySelector('[data-envdl-pick]');
  if (!main) return { found: false, html: '' };
  const mr = main.getBoundingClientRect();
  let c = main.parentElement, found = null, html = '';
  for (let depth = 0; c && depth < 4 && !found; c = c.parentElement, depth++) {
    if (!html || c.outerHTML.length < 3000) html = c.outerHTML;  // the closest wrapper that fits
    const cands = [...c.querySelectorAll('button, [role="button"], [aria-haspopup]')].filter(b => {
      if (b === main || main.contains(b) || b.contains(main)) return false;
      if (/^\s*download\b/i.test(b.innerText || '')) return false;
      const r = b.getBoundingClientRect();
      return r.width >= 1 && r.width <= 80 && r.left >= mr.right - 5 &&
             Math.abs((r.top + r.height / 2) - (mr.top + mr.height / 2)) <= 12;
    });
    cands.sort((a, b) => (b.hasAttribute('aria-haspopup') - a.hasAttribute('aria-haspopup')));
    found = cands[0] || null;
  }
  if (found) found.setAttribute('data-envdl-menu', '1');
  return { found: !!found, html: html.replace(/<svg[\s\S]*?<\/svg>/g, '<svg/>').slice(0, 3000) };
}
"""

# The length line in a stock video's details ("61 seconds"): a short element of its own.
VIDEO_SECONDS_JS = r"""
() => {
  for (const e of document.querySelectorAll('span, div, p, li, dd, td')) {
    if (e.children.length > 1) continue;
    const t = (e.innerText || '').trim();
    if (/^\d+\s+seconds?$/i.test(t) && e.getBoundingClientRect().width > 0) return t;
  }
  return null;
}
"""

# A size option's own text, e.g. "1080P (1920 x 1080 / 9.3 MB)".
SIZE_OPTION_TEXT_RE = re.compile(r"^\s*\S+\s*\(\s*\d+\s*x\s*\d+\s*/\s*[\d.,]+\s*[KMGT]B\s*\)\s*$", re.I)
SIZE_RE = re.compile(r"([\d.,]+)\s*([KMGT])B\b", re.I)


def option_megabytes(text: str) -> float | None:
    """Size in MB named in a size option such as "1080P (1920 x 1080 / 9.3 MB)"."""
    found = SIZE_RE.findall(text)
    if not found:
        return None
    number, unit = found[-1]
    try:
        value = float(number.replace(",", ""))
    except ValueError:
        return None
    return value * {"K": 1 / 1024, "M": 1, "G": 1024, "T": 1024 * 1024}[unit.upper()]


# Text and preview media of an item page. The first <video>/<audio> in <main> is the
# item's own preview; later ones belong to "similar items".
ITEM_JS = r"""
() => {
  const meta = n => (document.querySelector(`meta[property="${n}"],meta[name="${n}"]`) || {}).content || null;
  let main = document.querySelector('main');
  let panel = null;
  if (!main) {
    // Newer app (app.envato.com): no <main>; the item's details sit in a panel around its
    // own Download button, which comes before the related items' buttons.
    const dl = [...document.querySelectorAll('button')].find(b => /^download\b/i.test((b.innerText || '').trim()));
    for (let e = dl && dl.parentElement; e && e !== document.body; e = e.parentElement) {
      if (e.getBoundingClientRect().height > 1000) break;
      panel = e;
    }
    main = document.body;
  }
  let text = (panel || main).innerText || '';
  for (const stop of ['\nSimilar ', '\nMore from ', '\nMore from this series']) {
    const i = text.indexOf(stop);
    if (i > 200) text = text.slice(0, i);
  }
  text = text.split('\n')
    .filter(l => !/subscription from|Unlimited downloads|AI Tools:|Lifetime commercial|Easy cancellation|Subscribe to download|Download preview|Save to Workspace|Already have an account|Get unlimited/i.test(l))
    .join('\n').replace(/\n{3,}/g, '\n\n').trim().slice(0, 3000);
  const video = main.querySelector('video');
  const audio = [...document.querySelectorAll('audio, audio source')].map(a => a.src).filter(Boolean);
  const bigImg = [...document.querySelectorAll('img')].find(i => i.getBoundingClientRect().width > 300);
  return {
    title: (document.querySelector('h1') || {}).innerText || meta('og:title') ||
           document.title.replace(/\s+-\s+[^-]+\s+-\s+Envato\s*$/, '') || null,
    text,
    // Without og:image the first big picture is the item's for photos/graphics; video pages
    // show other items' covers too, and their preview video is used instead.
    image: meta('og:image') || (panel && bigImg && !main.querySelector('video') ? (bigImg.currentSrc || bigImg.src) : null),
    preview_video: video ? (video.currentSrc || video.src || (video.querySelector('source') || {}).src || null) : null,
    preview_audio: audio.find(u => /\.mp3(\?|$)/.test(u)) || audio[0] || null,
  };
}
"""


# Cookie-consent walls (shown to visitors from the EU/UK, e.g. a server hosted there).
# Envato uses Cookiebot and Ketch; the text match covers other tools and wording changes.
CONSENT_SELECTORS = (
    "#CybotCookiebotDialogBodyLevelButtonLevelOptinAllowAll",
    "#CybotCookiebotDialogBodyButtonAccept",
    "#CybotCookiebotDialogBodyLevelButtonAccept",
    "#lanyard_root button[aria-label*='Accept' i]",
    "#onetrust-accept-btn-handler",
)
CONSENT_TEXT_RE = re.compile(
    r"^\s*(accept|allow|agree|i agree|ok|okay|got it)( all)?( cookies)?( and (continue|close))?\s*$", re.I)


# Result pages autoplay dozens of video previews and load ad/analytics scripts. On a small
# server their decoding and scripting slow every page a lot; nothing here needs them (preview
# URLs are read from the page, and media.py fetches what the agent looks at by itself).
TRACKER_RE = re.compile(
    r"googletagmanager|google-analytics|doubleclick|googleadservices|googlesyndication|bat\.bing|"
    r"facebook\.(net|com)/tr|connect\.facebook|tiktok|hotjar|clarity\.ms|cdn\.segment|sentry|"
    r"datadoghq|newrelic|nr-data|braze|intercom|optimizely|amplitude|mixpanel", re.I)


# Set while a download runs: the site's download code may wait on its analytics calls, so
# nothing is blocked then.
_BLOCKING = {"paused": 0}


async def _skip_heavy_requests(route) -> None:
    req = route.request
    try:
        if not _BLOCKING["paused"] and (req.resource_type == "media" or TRACKER_RE.search(req.url)):
            await route.abort()
        else:
            await route.continue_()
    except Exception:
        pass  # the page went away meanwhile


class NotLoggedIn(Exception):
    pass


class DownloadFailed(Exception):
    pass


class Busy(Exception):
    """Too many requests are already waiting for the browser."""

    def __init__(self, waiting: int, retry_after: int) -> None:
        super().__init__(f"The service is busy ({waiting} requests waiting); try again in about {retry_after} seconds")
        self.retry_after = retry_after


class SearchFailed(Exception):
    """The search page loaded but showed no items, so it wasn't a real results page."""


def is_login_url(url: str) -> bool:
    p = urlparse(url or "")
    return (p.hostname or "") in LOGIN_HOSTS or "sign_in" in p.path or "/sign-in" in p.path


def find_download_url(data, strict: bool = False) -> str | None:
    """Find a file URL in a JSON response from the site's own download call.

    strict: only keys that say "download...url" count, for replies from other calls."""
    key_re = r"download.*url" if strict else r"download.*url|^url$"
    if isinstance(data, dict):
        for k, v in data.items():
            if isinstance(v, str) and v.startswith(("https://", "http://")) and re.search(key_re, k, re.I):
                return v
        for v in data.values():
            found = find_download_url(v, strict)
            if found:
                return found
    elif isinstance(data, list):
        for v in data:
            found = find_download_url(v, strict)
            if found:
                return found
    return None


FILE_URL_RE = re.compile(r"""https?://[^\s"'<>\\]+""")


def find_file_url_in_text(text: str) -> str | None:
    """Pick the file link out of a non-JSON reply, such as the newer app's download.data
    (a React Router data stream): a signed link, or one that names itself a download."""
    text = text.replace("\\u0026", "&").replace("\\/", "/")
    best = None
    for url in FILE_URL_RE.findall(text):
        host = urlparse(url).netloc.lower()
        if host.endswith(("app.envato.com", "elements.envato.com")) or TRACKER_RE.search(url):
            continue
        if re.search(r"X-Amz-Signature|Signature=|response-content-disposition|[?&]token=|Expires=", url, re.I):
            return url
        if best is None and re.search(r"download|\.(zip|jpe?g|png|mp4|mov|wav|mp3|otf|ttf)(\?|$)", url, re.I):
            best = url
    return best


def filename_from_response(headers: dict, url: str) -> str:
    cd = headers.get("content-disposition", "")
    m = re.search(r"filename\*=(?:UTF-8'')?([^;]+)", cd, re.I) or re.search(r'filename="?([^";]+)"?', cd, re.I)
    if m:
        return unquote(m.group(1).strip())
    return unquote(Path(urlparse(url).path).name) or "download"


class EnvatoBrowser:
    def __init__(self) -> None:
        self.session = None
        self.lock = asyncio.Lock()  # one search/download at a time
        self._start_lock = asyncio.Lock()
        self.last_used = time.monotonic()
        self.viewers = 0  # open interactive login viewers; the browser isn't idled while > 0
        self._login_cache: tuple[float, bool] | None = None
        # Envato redirects this account to app.envato.com (its newer site). Remembered across
        # restarts so the first search after a redeploy doesn't pay for the redirect.
        self.on_app = (config.DATA_DIR / "uses-app-envato").exists()
        self.waiting = 0  # requests waiting for the browser (not counting the one using it)
        self._avg_seconds = 10.0  # running average of one browser job, for "retry in N s"
        self._search_cache: dict[tuple, tuple[float, list[dict]]] = {}
        self._inflight: dict[tuple, dict] = {}

    def retry_after(self) -> int:
        """Rough seconds until a new request would get the browser."""
        return max(5, int((self.waiting + 1) * self._avg_seconds))

    @asynccontextmanager
    async def _slot(self, limit: bool = True):
        """Take the browser, waiting in line. With limit, a full line raises Busy at once."""
        if limit and config.MAX_QUEUE > 0 and self.waiting >= config.MAX_QUEUE:
            raise Busy(self.waiting, self.retry_after())
        self.waiting += 1
        try:
            await self.lock.acquire()  # a request that goes away while waiting leaves the line here
        finally:
            self.waiting -= 1
        started = time.monotonic()
        try:
            yield
        finally:
            self._avg_seconds = 0.7 * self._avg_seconds + 0.3 * (time.monotonic() - started)
            self.lock.release()

    # ---- lifecycle ----------------------------------------------------------------

    @property
    def running(self) -> bool:
        return self.session is not None

    @property
    def context(self):
        return self.session.context

    async def ensure_started(self) -> None:
        self.last_used = time.monotonic()
        if self.session is not None:
            return
        async with self._start_lock:
            if self.session is not None:
                return
            from scrapling.fetchers import AsyncStealthySession

            config.PROFILE_DIR.mkdir(parents=True, exist_ok=True)
            session = AsyncStealthySession(
                headless=True,
                user_data_dir=str(config.PROFILE_DIR),
                additional_args={"accept_downloads": True},
            )
            await session.start()
            await session.context.route("**/*", _skip_heavy_requests)
            if config.STATE_FILE.exists():
                try:
                    await session.load_state(config.STATE_FILE)
                except Exception as e:
                    log.warning("Restoring saved browser state failed: %s", e)
            self.session = session
            log.info("Browser started")

    async def save_state(self) -> None:
        if self.session is not None:
            try:
                await self.session.save_state(config.STATE_FILE)
            except Exception as e:
                log.warning("Saving browser state failed: %s", e)

    async def close(self) -> None:
        async with self._start_lock:
            session, self.session = self.session, None
            if session is None:
                return
            try:
                await session.save_state(config.STATE_FILE)
            except Exception as e:
                log.warning("Saving browser state failed: %s", e)
            try:
                await session.close()
            except Exception as e:
                log.warning("Closing browser failed: %s", e)
            log.info("Browser closed")

    async def restart(self) -> None:
        """Throw away the current browser (e.g. after it crashed) and start a fresh one."""
        log.warning("Restarting the browser")
        await self.close()
        await self.ensure_started()

    async def close_if_idle(self) -> None:
        idle = time.monotonic() - self.last_used
        if (self.session is not None and self.viewers == 0 and not self.lock.locked()
                and config.BROWSER_IDLE_MINUTES > 0 and idle > config.BROWSER_IDLE_MINUTES * 60):
            await self.close()

    def forget_login_status(self) -> None:
        self._login_cache = None

    # ---- login check --------------------------------------------------------------

    async def is_logged_in(self, force: bool = False) -> bool:
        if not force and self._login_cache and time.monotonic() - self._login_cache[0] < 300:
            return self._login_cache[1]
        async with self._slot(limit=False):  # a quick, rare check: never turned away
            await self.ensure_started()
            page = await self.context.new_page()
            try:
                await self._open(page, f"{config.ENVATO_BASE}/account/downloads")
                await page.wait_for_timeout(2500)
                ok = not is_login_url(page.url) and not await self._shows_sign_in(page)
            finally:
                await page.close()
                self.last_used = time.monotonic()
        self._login_cache = (time.monotonic(), ok)
        return ok

    @staticmethod
    async def _shows_sign_in(page) -> bool:
        """True when the page offers a sign-in link and no account menu, i.e. we're logged out."""
        for loc in (page.get_by_role("link", name=re.compile(r"^\s*sign in\s*$", re.I)),
                    page.get_by_role("button", name=re.compile(r"^\s*sign in\s*$", re.I))):
            try:
                if await loc.first.is_visible(timeout=500):
                    return True
            except Exception:
                pass
        return False

    # ---- cookie consent -----------------------------------------------------------

    @staticmethod
    async def _accept_consent(page, wait_ms: int = 2500) -> bool:
        """Click through a cookie-consent dialog if one is showing. True if it clicked."""
        deadline = time.monotonic() + wait_ms / 1000
        while True:
            for frame in page.frames:  # some consent tools render inside an iframe
                for sel in CONSENT_SELECTORS:
                    try:
                        loc = frame.locator(sel).first
                        if await loc.is_visible(timeout=50):
                            await loc.click(timeout=3000)
                            log.info("Accepted cookie consent (%s)", sel)
                            await page.wait_for_timeout(1500)
                            return True
                    except Exception:
                        pass
                try:
                    btn = frame.get_by_role("button", name=CONSENT_TEXT_RE)
                    for i in range(min(await btn.count(), 5)):
                        b = btn.nth(i)
                        if await b.is_visible(timeout=50):
                            label = (await b.inner_text()).strip()
                            await b.click(timeout=3000)
                            log.info("Accepted cookie consent (button %r)", label)
                            await page.wait_for_timeout(1500)
                            return True
                except Exception:
                    pass
            if time.monotonic() >= deadline:
                return False
            await page.wait_for_timeout(500)

    async def _open(self, page, url: str, timeout: int = 45000) -> None:
        """Go to an Envato page and get past a cookie-consent wall if one shows up."""
        await page.goto(url, wait_until="domcontentloaded", timeout=timeout)
        try:  # once a choice is stored, only take a quick look instead of waiting for a dialog
            decided = any(c["name"] == "CookieConsent" for c in await self.context.cookies(url))
        except Exception:
            decided = False
        if await self._accept_consent(page, wait_ms=0 if decided else 2500):
            await self.save_state()  # keep the choice so the wall doesn't come back
            if page.url.split("?")[0].rstrip("/") != url.split("?")[0].rstrip("/") and not is_login_url(page.url):
                # A full-page consent wall may leave us elsewhere; go back to what we asked for.
                try:
                    await page.goto(url, wait_until="domcontentloaded", timeout=timeout)
                except Exception:
                    pass

    # ---- search -------------------------------------------------------------------

    async def _wait_for_results(self, page, timeout: int = 20000) -> list[dict]:
        """Results of a search page once they've rendered: [] if none appear in time."""
        # On the newer app's category pages the results are only known once cards are marked
        # as search results; before that, other rows (recommendations...) can be on the page.
        ready = f"""() => {{
          if (document.querySelector('a[data-analytics-context-detail="search-results"]')) return true;
          const appCategory = location.hostname === 'app.envato.com' && !location.pathname.startsWith('/search/all');
          return !appCategory && ({SEARCH_JS})().length > 0;
        }}"""
        try:
            await page.wait_for_function(ready, timeout=timeout, polling=250)
        except Exception:
            return []
        items = await page.evaluate(SEARCH_JS)
        for _ in range(6):  # cards keep arriving for a moment; stop once the count holds
            await page.wait_for_timeout(400)
            again = await page.evaluate(SEARCH_JS)
            if len(again) == len(items):
                break
            items = again
        return items

    def _remember_app(self) -> None:
        try:
            config.DATA_DIR.mkdir(parents=True, exist_ok=True)
            (config.DATA_DIR / "uses-app-envato").touch()
        except OSError:
            pass

    @staticmethod
    def _app_search_url(query: str, category: str, page_no: int, max_seconds: int = 0) -> str:
        """Search URL on Envato's newer app, where signed-in accounts are redirected.
        max_seconds: for stock video, only clips up to this long (Envato's Length filter)."""
        term = quote_plus(query.strip())
        if category == "all":
            url = f"{APP_BASE}/search/all?term={term}"
        else:
            url = f"{APP_BASE}/search?itemType={'stock-video' if category == 'video' else category}&term={term}"
            if category == "video" and max_seconds > 0:
                url += f"&filter.min_media_length=0&filter.max_media_length={max_seconds}"
        return url + (f"&page={page_no}" if page_no > 1 else "")

    async def search_cached(self, query: str, category: str = "all", page_no: int = 1,
                            limit: bool = True, max_seconds: int | None = None) -> list[dict]:
        """search(), answered from memory for a few minutes, with identical searches that are
        running at the same time sharing one browser run. The run is dropped when every
        request waiting for it has gone away."""
        if max_seconds is None:
            max_seconds = config.MAX_VIDEO_SECONDS
        key = (" ".join(query.lower().split()), category, page_no, max_seconds if category == "video" else 0)
        now = time.monotonic()
        hit = self._search_cache.get(key)
        if hit and hit[0] > now:
            return hit[1]
        entry = self._inflight.get(key)
        if entry is None:
            task = asyncio.create_task(self.search(query, category, page_no, limit=limit, max_seconds=max_seconds))
            entry = self._inflight[key] = {"task": task, "users": 0}

            def finished(t: asyncio.Task, key=key, entry=entry) -> None:
                if self._inflight.get(key) is entry:
                    del self._inflight[key]
                if t.cancelled() or t.exception() is not None or config.SEARCH_CACHE_SECONDS <= 0:
                    return
                self._search_cache[key] = (time.monotonic() + config.SEARCH_CACHE_SECONDS, t.result())
                while len(self._search_cache) > 200:  # forget the oldest
                    del self._search_cache[next(iter(self._search_cache))]

            task.add_done_callback(finished)
        entry["users"] += 1
        try:
            return await asyncio.shield(entry["task"])
        finally:
            entry["users"] -= 1
            if entry["users"] == 0 and not entry["task"].done():
                entry["task"].cancel()  # everyone who wanted it has gone

    async def search(self, query: str, category: str = "all", page_no: int = 1, limit: bool = True,
                     max_seconds: int | None = None) -> list[dict]:
        if max_seconds is None:
            max_seconds = config.MAX_VIDEO_SECONDS
        slug = quote(re.sub(r"\s+", "-", query.strip().lower()), safe="-")
        url = f"{config.ENVATO_BASE}/{CATEGORIES[category]}/{slug}"
        if page_no > 1:
            url += f"/pg-{page_no}"
        app_url = self._app_search_url(query, category, page_no, max_seconds)
        async with self._slot(limit):
            await self.ensure_started()
            page = await self.context.new_page()
            try:
                await self._open(page, app_url if self.on_app else url)
                if not self.on_app and urlparse(page.url).hostname == "app.envato.com":
                    # Envato moved this account to its newer app. Its redirect drops the search
                    # term for some categories, so search there directly from now on.
                    log.info("Account uses app.envato.com; searching there")
                    self.on_app = True
                    self._remember_app()
                    await self._open(page, app_url)
                # Don't wait for "network idle": result pages stream video previews and never
                # go idle. Wait until the results are on the page, then until their count settles.
                items = await self._wait_for_results(page)
                if not items:  # maybe a consent dialog showed up late
                    if await self._accept_consent(page, wait_ms=1000):
                        await self.save_state()
                        items = await self._wait_for_results(page, timeout=10000)
                if not items:
                    # Envato shows fallback items even for nonsense queries, so an empty page
                    # means we got something else: a bot check, an error page, a redirect...
                    raise SearchFailed(await self._describe_page(page, f"search-{category}"))
            finally:
                await page.close()
                self.last_used = time.monotonic()
        return items

    # ---- item details ------------------------------------------------------------

    async def inspect(self, item_url: str, limit: bool = True) -> dict:
        """Details of one item for review: text info, preview media URLs and a screenshot."""
        async with self._slot(limit):
            await self.ensure_started()
            page = await self.context.new_page()
            try:
                await page.set_viewport_size({"width": 1280, "height": 900})
                await self._open(page, item_url)
                # Item pages stream previews and never go "network idle": wait for the item's
                # Download button (or the classic page's heading), then a moment for media.
                try:
                    await page.wait_for_function(
                        "() => [...document.querySelectorAll('button, a')].some(b => /^download\\b/i.test((b.innerText || '').trim()))"
                        " || !!document.querySelector('main h1')", timeout=15000, polling=250)
                except Exception:
                    pass
                await page.wait_for_timeout(800)
                info = await page.evaluate(ITEM_JS)
                info["screenshot"] = await page.screenshot(type="jpeg", quality=70)
                info["url"] = page.url.split("?")[0]
            finally:
                await page.close()
                self.last_used = time.monotonic()
        return info

    # ---- download -----------------------------------------------------------------

    async def download(self, item_id: str, item_url: str, project_name: str, limit: bool = True,
                       started: asyncio.Event | None = None, size: str | None = None,
                       max_seconds: int | None = None) -> dict:
        """Download one item into FILES_DIR/<item_id>/ and return its metadata.

        `started` is set once it's past the queue and pacing, when the site is about to be used:
        a download that has started isn't cancelled (it may already be licensed)."""
        async with self._slot(limit):
            wait = store.wait_seconds()
            if wait:
                await asyncio.sleep(wait)
            store.check_quota()
            await self.ensure_started()
            if started is not None:
                started.set()
            store.mark_download_started()
            try:
                return await self._download(item_id, item_url, project_name, size or config.DOWNLOAD_SIZE,
                                            config.MAX_VIDEO_SECONDS if max_seconds is None else max_seconds)
            finally:
                self.last_used = time.monotonic()

    async def _download(self, item_id: str, item_url: str, project_name: str, size: str = "default",
                        max_seconds: int = 0) -> dict:
        ctx = self.context
        loop = asyncio.get_running_loop()
        got_download: asyncio.Future = loop.create_future()
        sniffed: dict = {}
        pages = []
        trace: list[str] = []  # what the page did after the click, kept for failure reports
        clicked = {"at": None}

        def note(line: str) -> None:
            if clicked["at"] is not None and len(trace) < 300:
                trace.append(f"{time.monotonic() - clicked['at']:6.1f}s {line}")

        def on_download(d):
            if not got_download.done():
                got_download.set_result(d)

        async def inspect(resp):
            ctype = resp.headers.get("content-type") or ""
            if resp.request.resource_type not in ("image", "font", "stylesheet", "script") \
                    and not TRACKER_RE.search(resp.url):
                note(f"{resp.status} {resp.request.method} {resp.request.resource_type} {ctype[:40]} {resp.url[:200]}")
            # The newer app asks for the file with POST /download.data and gets a React Router
            # data stream (not JSON) back.
            if "url" not in sniffed and clicked["at"] is not None and "download.data" in resp.url:
                try:
                    body = await resp.text()
                except Exception as e:
                    note(f"  couldn't read the reply: {e}")
                    return
                note(f"  reply: {body[:3000]}")
                found = find_file_url_in_text(body)
                if found:
                    sniffed["url"] = found
                    sniffed["at"] = time.monotonic()
                return
            if "url" in sniffed or "json" not in ctype:
                return
            # Before the click only the site's own download calls count; after it, any JSON reply.
            if clicked["at"] is None and "download" not in resp.url.lower():
                return
            try:
                found = find_download_url(await resp.json(), strict="download" not in resp.url.lower())
            except Exception:
                return
            if found:
                sniffed["url"] = found
                sniffed["at"] = time.monotonic()

        def watch(p):
            pages.append(p)
            note(f"new tab {p.url}")
            p.on("download", on_download)
            p.on("response", lambda r: asyncio.ensure_future(inspect(r)))
            p.on("requestfailed", lambda r: note(f"FAILED {r.method} {r.resource_type} {r.failure} {r.url[:200]}"))
            p.on("console", lambda m: note(f"console.{m.type}: {m.text[:300]}") if m.type in ("error", "warning") else None)
            p.on("pageerror", lambda e: note(f"pageerror: {str(e)[:300]}"))
            p.on("framenavigated", lambda f: note(f"navigated {f.url[:200]}") if f == p.main_frame else None)

        ctx.on("page", watch)
        page = await ctx.new_page()
        if page not in pages:
            watch(page)
        try:
            await self._open(page, item_url, timeout=60000)
            if is_login_url(page.url):
                raise NotLoggedIn()
            button, subscribe_only = await self._find_download_button(page, item_id)
            if button is None:
                if await self._shows_sign_in(page):
                    raise NotLoggedIn()
                if subscribe_only:
                    raise DownloadFailed("This account doesn't have an active subscription for downloads")
                raise DownloadFailed("Couldn't find the Download button on the item page")
            if max_seconds > 0 and "/stock-video/" in item_url:
                seconds = await self._video_seconds(page)
                if seconds is not None and seconds > max_seconds:
                    raise DownloadFailed(f"This video is {seconds} seconds long; the limit is {max_seconds} "
                                         "seconds (MAX_VIDEO_SECONDS). Pick a shorter one.")
            _BLOCKING["paused"] += 1
            clicked["at"] = time.monotonic()
            # Choosing a size from the list starts the download; with no list, the button does.
            quality = await self._pick_size(page, size, note) if size in ("smallest", "largest") else None
            if quality is None:
                await button.click()
            else:
                note(f"picked size: {quality}")

            deadline = time.monotonic() + 90
            dialog_attempts = 0
            while not got_download.done():
                if time.monotonic() > deadline:
                    break
                if "url" in sniffed and time.monotonic() - sniffed["at"] > 5:
                    break  # the site handed out a file URL but the browser didn't start a download
                if await self._shows_paywall(page):
                    raise DownloadFailed("Envato asked to subscribe: the signed-in account doesn't have an "
                                         "active Elements subscription")
                if dialog_attempts < 4 and await self._handle_licence_dialog(page, project_name):
                    dialog_attempts += 1
                await asyncio.wait([got_download], timeout=1.5)

            dest = store.item_dir(item_id)
            dest.mkdir(parents=True, exist_ok=True)
            if got_download.done():
                d = got_download.result()
                filename = store.safe_filename(d.suggested_filename)
                await asyncio.wait_for(d.save_as(dest / filename), timeout=config.DOWNLOAD_TIMEOUT_SECONDS)
            elif "url" in sniffed:
                filename = await self._fetch(sniffed["url"], dest)
            else:
                raise DownloadFailed("The download didn't start")
        except Exception as e:
            await self._debug_snapshot(page, item_id, trace)
            if isinstance(e, (NotLoggedIn, DownloadFailed)):
                if isinstance(e, NotLoggedIn):
                    self._login_cache = (time.monotonic(), False)
                raise
            raise DownloadFailed(str(e).splitlines()[0][:300] if str(e) else type(e).__name__) from e
        finally:
            if clicked["at"] is not None:
                _BLOCKING["paused"] -= 1
            ctx.remove_listener("page", watch)
            for p in pages:
                try:
                    await p.close()
                except Exception:
                    pass

        meta = {
            "item_id": item_id,
            "item_url": item_url,
            "filename": filename,
            "size": (dest / filename).stat().st_size,
            "project_name": project_name,
            **({"quality": quality} if quality else {}),
            "downloaded_at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
        }
        store.save_meta(meta)
        try:
            config.DEBUG_DIR.mkdir(parents=True, exist_ok=True)
            (config.DEBUG_DIR / "last-download.txt").write_text(
                f"{meta['downloaded_at']} item={item_id} file={filename}\n"
                + "".join(line + "\n" for line in trace), encoding="utf-8")
        except Exception:
            pass
        store.log_download({"at": meta["downloaded_at"], "item_id": item_id, "item_url": item_url,
                            "project_name": project_name, "filename": filename, "size": meta["size"]})
        self._login_cache = (time.monotonic(), True)
        return meta

    async def _find_download_button(self, page, item_id: str):
        """Return (locator of the item's Download button or None, only-a-subscribe-button-shown)."""
        if config.DOWNLOAD_BUTTON_SELECTOR:
            loc = page.locator(config.DOWNLOAD_BUTTON_SELECTOR).first
            try:
                await loc.wait_for(state="visible", timeout=20000)
                return loc, False
            except Exception:
                return None, False
        deadline = time.monotonic() + 20
        result = {}
        while time.monotonic() < deadline:
            try:
                result = await page.evaluate(PICK_DOWNLOAD_JS, item_id)
            except Exception:
                result = {}
            if result.get("found"):
                return page.locator("[data-envdl-pick]").first, False
            await page.wait_for_timeout(1000)
        return None, bool(result.get("subscribe"))

    @staticmethod
    async def _video_seconds(page) -> int | None:
        """A stock video's length from its page, which lists it as e.g. "61 seconds"."""
        try:
            text = await page.evaluate(VIDEO_SECONDS_JS)
        except Exception:
            return None
        m = re.fullmatch(r"(\d+)\s+seconds?", text or "", re.I)
        return int(m.group(1)) if m else None

    async def _pick_size(self, page, size: str, note=lambda line: None) -> str | None:
        """Open the Download button's list of sizes, if it has one, and click the smallest (or
        largest) option, which starts the download. Returns the option's text, or None when
        there's no list to choose from (then the Download button itself is clicked)."""
        try:
            probe = await page.evaluate(MENU_TOGGLE_JS)
        except Exception as e:
            note(f"size list: couldn't look for it ({e})")
            return None
        note(f"size list: arrow {'found' if probe.get('found') else 'not found'}; around the button: "
             f"{probe.get('html', '')}")
        if not probe.get("found"):
            return None
        toggle = page.locator("[data-envdl-menu]").first
        options = page.locator('[role="menuitem"], [role="menuitemradio"], [role="menuitemcheckbox"], '
                               '[role="option"]').filter(has_text=SIZE_RE).or_(
            page.get_by_text(SIZE_OPTION_TEXT_RE))

        async def shown() -> bool:
            try:
                await options.first.wait_for(state="visible", timeout=2500)
                return True
            except Exception:
                return False

        # Menus like this one open on a key press or a pointer press; a plain click doesn't
        # always register, so try the keyboard first.
        opened = False
        for how in ("Enter", "ArrowDown", "click", "Space", "click"):
            try:
                if how == "click":
                    await toggle.click(timeout=5000)
                else:
                    await toggle.focus(timeout=5000)
                    await page.keyboard.press(how)
            except Exception as e:
                note(f"size list: {how} failed ({str(e).splitlines()[0][:150]})")
                continue
            if await shown():
                note(f"size list: opened with {how}")
                opened = True
                break
        if not opened:
            note("size list: didn't open")
            return None
        choices = []
        for i in range(await options.count()):
            try:
                if not await options.nth(i).is_visible():
                    continue
                text = " ".join((await options.nth(i).inner_text()).split())
            except Exception:
                continue
            mb = option_megabytes(text)
            if mb is not None:
                choices.append((mb, i, text))
        note(f"size list: options {[c[2] for c in choices]}")
        if not choices:
            await page.keyboard.press("Escape")
            return None
        mb, i, text = (min if size == "smallest" else max)(choices)
        log.info("Downloading the %s size: %s", size, text)
        await options.nth(i).click()
        return text

    @staticmethod
    async def _shows_paywall(page) -> bool:
        """True when clicking Download opened a "Subscribe to download" / "Choose your plan" prompt."""
        for loc in (page.get_by_text(re.compile(r"^\s*subscribe to download\s*$", re.I)),
                    page.get_by_role("button", name=re.compile(r"^\s*choose your plan\s*$", re.I)),
                    page.get_by_role("link", name=re.compile(r"^\s*choose your plan\s*$", re.I))):
            try:
                if await loc.first.is_visible(timeout=200):
                    return True
            except Exception:
                pass
        return False

    async def _handle_licence_dialog(self, page, project_name: str) -> bool:
        """Fill in and confirm Envato's "which project is this for?" dialog. True if it acted."""
        dialog = page.get_by_role("dialog").last
        try:
            if not await dialog.is_visible(timeout=300):
                return False
        except Exception:
            return False

        # 1. An existing project with this name: pick it.
        try:
            option = dialog.get_by_text(project_name, exact=True).first
            if await option.is_visible(timeout=300):
                await option.click()
        except Exception:
            pass

        # 2. A project-name box: type the name.
        field = dialog.locator(config.PROJECT_INPUT_SELECTOR) if config.PROJECT_INPUT_SELECTOR else \
            dialog.locator('input[type="text"], input:not([type]), textarea')
        try:
            if await field.count() and await field.first.is_visible(timeout=300):
                if not (await field.first.input_value()).strip():
                    await field.first.fill(project_name)
        except Exception:
            pass

        # 3. Confirm.
        confirm = dialog.locator(config.CONFIRM_BUTTON_SELECTOR).first if config.CONFIRM_BUTTON_SELECTOR else None
        if confirm is None:
            buttons = dialog.get_by_role("button", name=CONFIRM_BTN_RE)
            n = await buttons.count()
            for i in range(n):
                if await buttons.nth(i).is_enabled():
                    confirm = buttons.nth(i)
                    break
        if confirm is None:
            return False
        try:
            await confirm.click(timeout=3000)
            return True
        except Exception:
            return False

    async def _fetch(self, url: str, dest: Path) -> str:
        """Stream a file URL to disk with the browser's cookies."""
        cookies = {c["name"]: c["value"] for c in await self.context.cookies(url)}
        ua = await self.context.pages[0].evaluate("navigator.userAgent") if self.context.pages else None
        headers = {"User-Agent": ua} if ua else {}
        async with httpx.AsyncClient(follow_redirects=True, timeout=httpx.Timeout(60, read=300)) as client:
            async with client.stream("GET", url, cookies=cookies, headers=headers) as r:
                r.raise_for_status()
                filename = store.safe_filename(filename_from_response(r.headers, str(r.url)))
                with (dest / filename).open("wb") as f:
                    async for chunk in r.aiter_bytes(1 << 20):
                        f.write(chunk)
        return filename

    async def _describe_page(self, page, name: str) -> str:
        """One line saying what an unexpected page shows; also saves a screenshot for debugging."""
        try:
            title = (await page.title()).strip()
        except Exception:
            title = ""
        try:
            text = await page.evaluate("() => (document.body && document.body.innerText) || ''")
        except Exception:
            text = ""
        text = re.sub(r"\s+", " ", text).strip()[:200]
        try:
            config.DEBUG_DIR.mkdir(parents=True, exist_ok=True)
            await page.screenshot(path=str(config.DEBUG_DIR / f"{name}.png"), full_page=False)
        except Exception:
            pass
        blocked = re.search(r"just a moment|attention required|verify you are human|access denied|captcha|"
                            r"unusual traffic|blocked|cloudflare", f"{title} {text}", re.I)
        consent = re.search(r"cookie|consent", f"{title} {text}", re.I)
        kind = ("Envato blocked or challenged the server's browser" if blocked else
                "Envato showed a cookie-consent page the browser couldn't get past" if consent else
                "Envato didn't show search results")
        desc = f"{kind} (page {page.url!r}, title {title!r}, text {text!r})"
        log.warning("%s", desc)
        return desc

    async def _debug_snapshot(self, page, item_id: str, trace: list[str] | None = None) -> None:
        try:
            config.DEBUG_DIR.mkdir(parents=True, exist_ok=True)
            (config.DEBUG_DIR / "last-failure.txt").write_text(
                f"{datetime.now(timezone.utc).isoformat()} item={item_id} url={page.url}\n"
                + "".join(line + "\n" for line in trace or []), encoding="utf-8")
            await page.screenshot(path=str(config.DEBUG_DIR / "last-failure.png"), full_page=False)
        except Exception:
            pass
