"""MCP tools that let Claude Code search, look at and download Envato Elements items.

Claude Code starts this over stdio for each agent run (see agent.py). The tools call the
main service over HTTP, so the signed-in browser, pacing and licence log stay in one place.
Limits per run (item views, downloads) are enforced here, not left to the prompt.
"""
import base64
import json
import os

import httpx
from mcp.server.mcpserver import Image, MCPServer

from app import media

API = os.environ.get("ENVATO_API_URL", "http://127.0.0.1:8000").rstrip("/")
KEY = os.environ.get("ENVATO_API_KEY", "")
JOB_FILE = os.environ.get("ENVATO_JOB_FILE", "")
PROJECT = os.environ.get("ENVATO_PROJECT_NAME", "")
MAX_VIEWS = int(os.environ.get("ENVATO_MAX_VIEWS", "8"))
MAX_DOWNLOADS = int(os.environ.get("ENVATO_MAX_DOWNLOADS", "1"))
CATEGORIES = ["all", "video", "video-templates", "music", "sound-effects", "photos", "graphics",
              "graphic-templates", "presentation-templates", "fonts", "3d", "web-templates"]

state = {"views": 0, "downloads": 0}
server = MCPServer("envato", instructions=(
    "Tools for finding and downloading Envato Elements items. Search first, open the most promising "
    "items with view_item to see their previews, then download only the one item that best fits."))


async def _call(method: str, path: str, timeout: float = 120, **kw) -> httpx.Response | str:
    """Call the main service; returns the response, or an error message for Claude."""
    try:
        async with httpx.AsyncClient(base_url=API, headers={"X-API-Key": KEY}, timeout=timeout) as c:
            return await c.request(method, path, **kw)
    except httpx.TimeoutException:
        return "Error: the Envato service took too long to answer."
    except httpx.HTTPError as e:
        return f"Error: couldn't reach the Envato service ({type(e).__name__})."


def _error(r: httpx.Response) -> str:
    try:
        detail = r.json().get("detail")
    except Exception:
        detail = None
    return f"Error ({r.status_code}): {detail or r.text[:300]}"


@server.tool(structured_output=False)
async def search_envato(query: str, category: str = "all", page: int = 1) -> list:
    """Search Envato Elements. Returns a numbered list (title + item URL) and a contact sheet
    of thumbnails labelled with the same numbers (#1, #2, ...).

    category: one of all, video, video-templates, music, sound-effects, photos, graphics,
    graphic-templates, presentation-templates, fonts, 3d, web-templates.
    Use short keyword queries (2-4 words), like a person typing into the site's search box.
    """
    if category not in CATEGORIES:
        return [f"Error: category must be one of {', '.join(CATEGORIES)}"]
    r = await _call("GET", "/api/search", params={"q": query, "type": category, "page": page})
    if isinstance(r, str):
        return [r]
    if r.status_code != 200:
        return [_error(r)]
    items = r.json()["items"][:24]
    if not items:
        return [f"No results for '{query}' in {category}."]
    lines = [f"{len(items)} results for '{query}' ({category}, page {page}):"]
    lines += [f"#{i} {it['title'] or '(untitled)'} | {it['url']}" for i, it in enumerate(items, 1)]
    out: list = ["\n".join(lines)]
    sheet = await media.thumbnail_sheet(items)
    if sheet:
        out.append(Image(data=sheet, format="jpeg"))
    return out


@server.tool(structured_output=False)
async def view_item(url: str) -> list:
    """Open one item: its details (length, resolution, fps, tempo, tags, description...), a
    screenshot of its page, and preview media as images: for video a grid of frames spread
    across the clip, for music a waveform (you can't hear it; judge music by its details),
    for photos/graphics the preview image. Previews carry an Envato watermark; ignore it.
    """
    if state["views"] >= MAX_VIEWS:
        return [f"Error: view limit reached ({MAX_VIEWS} items per request). Decide from what you've seen."]
    state["views"] += 1
    r = await _call("GET", "/api/item", timeout=240, params={"url": url})
    if isinstance(r, str):
        state["views"] -= 1
        return [r]
    if r.status_code != 200:
        return [_error(r)]
    info = r.json()
    head = [f"Item {info['item_id']}: {info.get('title') or ''}", f"URL: {info['url']}"]
    if info.get("preview_duration"):
        head.append(f"Preview length: {info['preview_duration']:.1f}s")
    out: list = ["\n".join(head) + "\n\n" + (info.get("text") or "")]
    for img in info.get("images", []):
        out.append(f"[{img['label']}]")
        out.append(Image(data=base64.b64decode(img["data"]), format="jpeg"))
    out.append(f"(Item views used: {state['views']}/{MAX_VIEWS})")
    return out


@server.tool(structured_output=False)
async def download_item(url: str) -> str:
    """Download the chosen item with the account's licence, registered to this request's
    project. Call it once, for the single best item, after you've viewed it."""
    if state["downloads"] >= MAX_DOWNLOADS:
        return f"Error: download limit reached ({MAX_DOWNLOADS} per request)."
    state["downloads"] += 1
    r = await _call("POST", "/api/download", timeout=float(os.environ.get("ENVATO_DOWNLOAD_TIMEOUT", "1900")),
                    json={"url": url, "project_name": PROJECT})
    if isinstance(r, str) or r.status_code != 200:
        state["downloads"] -= 1  # a failed attempt doesn't use up the allowance
        return r if isinstance(r, str) else _error(r)
    meta = r.json()
    if JOB_FILE:
        with open(JOB_FILE, "a", encoding="utf-8") as f:
            f.write(json.dumps(meta) + "\n")
    size = (f" The service picked the {meta['quality']} version, not the item's largest; say so if you "
            "mention the resolution.") if meta.get("quality") else ""
    return f"Downloaded {meta['filename']} ({meta['size']} bytes) for item {meta['item_id']}.{size}"


if __name__ == "__main__":
    server.run()
