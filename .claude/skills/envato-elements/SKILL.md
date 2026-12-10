---
name: envato-elements
description: Find, review and download stock media (video, music, sound effects, photos, graphics, templates, fonts, 3D) from Envato Elements through the self-hosted Envato downloader service. Use when a task needs a stock asset from Envato Elements, a download link for an Envato item URL, a search of Envato's catalogue, or an AI pick of the best item for a brief.
---

# Envato Elements downloader

A self-hosted HTTP service that drives a signed-in Envato Elements browser on a server. Through it you can search the catalogue, inspect an item's previews, download an item under the account's licence, or hand a plain-language brief to a built-in review agent that picks and downloads the best match.

## Setup

You need two values:

- `ENVATO_API_URL`: `https://envto.169.58.7.22.sslip.io` (the dashboard is at the same address).
- `ENVATO_API_KEY`: the API key (Coolify variable `SERVICE_PASSWORD_64_APIKEY`). It is kept out of git, in a `.env` file next to this SKILL.md.

Load both from that file (path relative to the repo root):

```bash
set -a; . .claude/skills/envato-elements/.env; set +a
```

If the file is missing (for example on another machine) and `ENVATO_API_KEY` isn't set in the environment, ask the user for the key; never guess it. Don't copy the key into committed files.

Send the key on every `/api/*` call as `X-API-Key: $ENVATO_API_KEY` (or `Authorization: Bearer ...`).

Check the service first:

```bash
curl -s -H "X-API-Key: $ENVATO_API_KEY" "$ENVATO_API_URL/api/status?check=1"
```

If `logged_in` is `false`, stop and tell the user to open the dashboard (`$ENVATO_API_URL/`) and click **Sign in**. Only a human can sign in; you can't do it through the API.

## Rules

- **Licence:** downloads are for the user's own projects only. Always pass a meaningful `project_name` (the project the licence is registered to); ask the user if you don't know it.
- **Download sparingly.** Every download counts against a daily cap (`MAX_DOWNLOADS_PER_DAY`) and is paced (one at a time, ~15 s apart). Search and inspect first; download only the item you've chosen. Never loop over search results downloading everything.
- **Requests are serialized.** Long calls are normal: a download can take minutes, an agent run up to ~25 minutes. Use long client timeouts (`curl --max-time 1900`) and don't fire parallel requests.
- **Videos longer than `MAX_VIDEO_SECONDS` (default 29 s)** are filtered out of search and refused on download unless you pass `max_seconds` (0 = any length).
- **Multi-size items** (4K / 1080p) download the smallest size by default. Pass `"size": "largest"` only when the user needs it. If the response has a `quality` field, that's the size you got; report it accurately.
- Signed `file_url` links need no API key and expire (`LINK_TTL_HOURS`, default 24 h). Stored files are deleted after `FILE_TTL_HOURS`.

## Option A: let the review agent do it (one call)

Best when the user describes what they want rather than naming an item.

```bash
curl -s --max-time 1800 -X POST "$ENVATO_API_URL/api/agent" \
  -H "X-API-Key: $ENVATO_API_KEY" -H "Content-Type: application/json" \
  -d '{"brief": "Aerial drone shot of a city skyline at night, slow move, no text or logos", "category": "video", "project_name": "Tech conf 2027"}'
```

Body fields: `brief` (required), `category` (see list below, default `all`), `project_name`, `download` (`false` = pick only), `wait` (`false` = return a job id immediately; then poll `GET /api/agent/{id}?wait=60`).

Read `result.status`:
- `downloaded`: the file is at `file.file_url`. Report `result.chosen` (title, url, reasons, concerns) and the alternatives.
- `picked`: review-only; nothing downloaded.
- `no_match`: nothing fit; show `result.summary` and `result.alternatives`.
- `error`: read `result.summary` (often "not signed in").

A job `status` of `failed` means the agent itself crashed; read `error`.

## Option B: do it step by step

1. **Search**
   ```bash
   curl -s -G -H "X-API-Key: $ENVATO_API_KEY" "$ENVATO_API_URL/api/search" \
     --data-urlencode "q=drone city night" -d type=video -d page=1
   ```
   Returns `items[]` with `id`, `url`, `title`, `thumbnail`, `preview`. Use short 2-4 word keyword queries. Optional `max_seconds` for videos.

2. **Inspect** (optional, slow, opens the item page)
   ```bash
   curl -s -G --max-time 300 -H "X-API-Key: $ENVATO_API_KEY" "$ENVATO_API_URL/api/item" --data-urlencode "url=<item url>"
   ```
   Returns `text` (length, resolution, fps, tempo, tags, description), `preview_duration`, and `images[]` (base64 JPEG: page screenshot, frames across a video preview, or an audio waveform). Previews carry a watermark; ignore it.

3. **Download**
   ```bash
   curl -s --max-time 1900 -X POST "$ENVATO_API_URL/api/download" \
     -H "X-API-Key: $ENVATO_API_KEY" -H "Content-Type: application/json" \
     -d '{"url": "<item url>", "project_name": "<project>"}'
   ```
   Optional body fields: `size` (`smallest` | `largest` | `default`), `max_seconds`, `force` (re-download instead of returning the stored copy). Add `?response=file` to get the file bytes instead of JSON.

   Response: `item_id`, `filename`, `size` (bytes), `file_url` (signed link), `link_expires_at`, `cached`. Fetch the file with `curl -L -o "<filename>" "<file_url>"` if the user wants it locally.

Item URLs may be from `elements.envato.com` or `app.envato.com`; both work.

## Other endpoints

| Call | Use |
|---|---|
| `GET /api/files` | Stored files with fresh signed links |
| `DELETE /api/files/{item_id}` | Delete a stored file |
| `GET /api/log?limit=50` | Licence record of past downloads |
| `GET /api/agent?limit=20` | Recent agent jobs |
| `GET /api/debug/last-failure` | Screenshot of the last failed download |
| `GET /health` | Unauthenticated health check |

Categories (`type` / `category`): `all, video, video-templates, music, sound-effects, photos, graphics, graphic-templates, presentation-templates, fonts, 3d, web-templates`.

## Errors

| Status | Meaning | What to do |
|---|---|---|
| 409 | Envato session signed out | Ask the user to sign in from the dashboard |
| 422 | Not an Elements item URL, or bad category | Fix the input |
| 429 | Daily cap reached, or service/agent queue busy | Respect `Retry-After`; don't retry in a tight loop |
| 502 | Download/search failed. The `detail` says why: video longer than the limit (pick a shorter clip or pass `max_seconds`), no active subscription, or a page change | Read `detail`; retry once later if it's unclear; if it persists, check `/api/debug/last-failure` and tell the user |

## Option C: MCP tools (agents with MCP support)

With this repo checked out and its requirements installed (`pip install -r requirements.txt`, plus `ffmpeg` on PATH), the service's own MCP server gives you `search_envato` (results plus a numbered thumbnail sheet), `view_item` (details plus preview frames) and `download_item`:

```json
{"mcpServers": {"envato": {
  "command": "python", "args": ["-m", "app.mcp_server"], "cwd": "<path to this repo>",
  "env": {"ENVATO_API_URL": "<service url>", "ENVATO_API_KEY": "<key>",
          "ENVATO_PROJECT_NAME": "<project>", "ENVATO_MAX_VIEWS": "8", "ENVATO_MAX_DOWNLOADS": "1"}}}}
```

The view and download limits are per server process; restart the server for a new task.
