# Envato Elements downloader + review agent

A small self-hosted service that downloads items from Envato Elements using your own subscription and returns them by API or from a dashboard. It's built for Coolify and runs as one container: FastAPI plus a headless Chromium (Scrapling) that holds your Envato session.

Envato has no public download API for Elements, so the service drives the website the way you would. It opens the item page, clicks **Download**, enters the project name in the licence dialog, and saves the file it receives. Each download is registered to a project in your Envato account, the same as a manual download.

> **Use it for your own projects only.** Envato's licence covers the subscriber's own projects; passing files on to other people isn't allowed. Downloads are paced (`MIN_SECONDS_BETWEEN_DOWNLOADS`, `MAX_DOWNLOADS_PER_DAY`) so the account behaves like one person downloading. Raising the limits a lot makes it more likely that Envato flags the account.

## Deploy on Coolify

1. **Put this folder in its own Git repo** (Coolify builds from Git):
   ```bash
   cd envato
   git init -b main && git add . && git commit -m "Envato downloader"
   git remote add origin git@github.com:<you>/envato-downloader.git && git push -u origin main
   ```
2. In Coolify: **+ New → Private Repository**, choose the repo and branch `main`. Set **Build Pack** to `Docker Compose` and **Docker Compose Location** to `/docker-compose.coolify.yml`.
3. **Domain:** in the `envato` service, set Domains to `https://envato.yourdomain.com:8000`. The `:8000` is the container port; the public URL stays `https://envato.yourdomain.com`.
4. **Deploy.** The first build takes a few minutes because it downloads Chromium.
5. In **Environment Variables**, copy the two generated secrets:
   - `SERVICE_PASSWORD_ADMIN` is the dashboard password (user `admin`).
   - `SERVICE_PASSWORD_64_APIKEY` is the API key for n8n and other clients.
6. **Sign in to Envato once:** open the dashboard and click **Sign in**. A live view of the browser running on the server opens. Sign in to your Envato account as usual; if a "verify you are human" check appears, complete it yourself. Click **Done**. The header should then show **Signed in**.

   You must sign in from the server, not your own PC, because sessions are tied to the IP and browser they were created on. When downloads start returning `409 Not signed in`, repeat this step.

Keep **one replica**: the session and pacing live in the process. Back up the `envato-data` volume, which holds the browser profile (your login), the files and the download log.

## API

Authenticate with `X-API-Key: <key>` or `Authorization: Bearer <key>`. Dashboard Basic Auth also works.

### Download an item

```http
POST /api/download
Content-Type: application/json
X-API-Key: <key>

{"url": "https://elements.envato.com/aerial-drone-view-of-the-city-in-4k-resolution-QF2YEFK",
 "project_name": "Client promo Dec"}
```

The response is returned once the file is on the server. Large 4K files can take minutes, so set a long client timeout.

```json
{
  "item_id": "QF2YEFK",
  "filename": "aerial-drone-view-....zip",
  "size": 734003200,
  "project_name": "Client promo Dec",
  "downloaded_at": "2026-12-09T13:40:12+00:00",
  "file_url": "https://envato.yourdomain.com/files/QF2YEFK/aerial-....zip?expires=...&sig=...",
  "link_expires_at": 1765374012,
  "cached": false
}
```

- `file_url` is a signed link that needs no API key. It expires after `LINK_TTL_HOURS`. Hand it to the next step (n8n, ffmpeg, upload).
- Add `?response=file` to receive the file itself in the response body instead of JSON.
- `project_name` is optional; `DEFAULT_PROJECT_NAME` is used when it's missing.
- Requesting the same item again returns the stored copy (`"cached": true`) without downloading it from Envato again. Send `"force": true` to download it again.

| Status | Meaning |
|---|---|
| 409 | Not signed in. Open the dashboard and click **Sign in**. |
| 422 | Not an Elements item URL. |
| 429 | Daily limit reached (`Retry-After` header). |
| 502 | Download failed. `GET /api/debug/last-failure` shows a screenshot of the page at the moment it failed. |

Requests are processed one at a time; extra requests wait their turn.

### Other endpoints

| | |
|---|---|
| `GET /api/search?q=drone city&type=video&page=1` | Search results: `id`, `url`, `title`, `thumbnail`, `preview`. `type` is one of `all, video, video-templates, music, sound-effects, photos, graphics, graphic-templates, presentation-templates, fonts, 3d, web-templates`. |
| `GET /api/status?check=1` | `logged_in`, downloads today, daily limit. `check=1` actually visits Envato to check the session. |
| `GET /api/files` | Stored files with fresh signed links. |
| `DELETE /api/files/{item_id}` | Delete a stored file. |
| `GET /api/log?limit=50` | Download log: item, project, time. This is your licence record and is kept forever in `/data/downloads.jsonl`. |
| `GET /api/debug/last-failure` | Screenshot of the last failed download. |
| `GET /health` | Unauthenticated health check. |

### n8n

Use an **HTTP Request** node with Method `POST` and URL `https://envato.yourdomain.com/api/download`. Add the header `X-API-Key`, send the JSON body `{"url": "{{ $json.url }}", "project_name": "..."}`, and set **Options → Timeout** to `1800000` (30 min). Then use `{{ $json.file_url }}` in the next node. To get the binary directly, add `?response=file` and set **Response Format** to `File`.


## Review agent (Claude Code)

The container also has the Claude Code CLI. Send it a brief in plain words. It searches Envato with the service's tools and looks at the best candidates: frames from across each preview clip, specs, tags and description. It picks the item that fits best, downloads it, and returns its review with the runner-ups.

Claude gets only three tools: `search_envato`, `view_item` and `download_item`. It has no shell, files or web access. Each request can view at most `AGENT_MAX_ITEM_VIEWS` items and download one, and those limits are enforced in the tools, not just the prompt. Music can't be listened to, so Claude judges it by tempo, mood tags, vocals, description and a waveform picture, and says so.

### Connect your Claude subscription

1. On your PC, run `claude setup-token` and sign in with your Claude account. It prints a long-lived token.
2. In Coolify, set the environment variable `CLAUDE_CODE_OAUTH_TOKEN` to that token and redeploy.

Agent runs count against your Claude plan's usage limits. A typical request takes 1-4 minutes and about 10 turns. To use a Console API key instead, set `ANTHROPIC_API_KEY` in place of the token.

### Ask it

```http
POST /api/agent
X-API-Key: <key>
Content-Type: application/json

{"brief": "Aerial drone shot of a city skyline at night, 4K, slow smooth move, no text or logos. Opener for a tech conference promo.",
 "category": "video",
 "project_name": "Tech conf 2027"}
```

The call waits until Claude is done (set the n8n timeout to about 25 minutes). Send `"wait": false` to get a job id at once, then poll `GET /api/agent/{id}?wait=60`. Send `"download": false` for review only.

```json
{
  "id": "95aab79927452542",
  "status": "done",
  "duration_seconds": 112,
  "result": {
    "status": "downloaded",
    "summary": "Picked a 4K ProRes aerial of the lit Manhattan skyline...",
    "chosen": {"item_id": "T6Q4HNT", "url": "https://elements.envato.com/...-T6Q4HNT", "title": "...",
               "score": 8.5, "reasons": ["4096x2160 ProRes, 15s, horizontal", "..."],
               "concerns": ["Small lit signs may read as logos at full resolution", "..."]},
    "alternatives": [{"item_id": "PY2SERL", "url": "...", "title": "...", "score": 8, "note": "More dusk than night..."}],
    "queries_tried": ["aerial city skyline night", "drone skyscrapers night 4k"]
  },
  "file": {"filename": "...", "size": 734003200, "file_url": "https://envato.yourdomain.com/files/T6Q4HNT/...?expires=...&sig=..."}
}
```

`result.status` is one of:
- `downloaded`: `file.file_url` has the file.
- `picked`: review-only mode.
- `no_match`: nothing fit the brief well enough; read `summary` and `alternatives`.
- `error`: Claude couldn't finish, for example because Envato isn't signed in; `summary` says why.

A job with `status: "failed"` means the CLI itself failed; read `error`.

Requests run one at a time; others queue. The dashboard has an **Ask the agent** box for the same thing.

| Variable | Default | |
|---|---|---|
| `CLAUDE_CODE_OAUTH_TOKEN` | – | From `claude setup-token` (your Claude plan) |
| `CLAUDE_MODEL` | Claude Code default | e.g. `opus`, `sonnet` |
| `CLAUDE_EFFORT` | default | `low` … `max` |
| `AGENT_MAX_ITEM_VIEWS` | `8` | Detailed item looks per request |
| `AGENT_MAX_TURNS` | `40` | |
| `AGENT_TIMEOUT_SECONDS` | `1200` | |
| `GET /api/item?url=` | | The data the agent sees for one item: details, page screenshot, preview frames/waveform (base64 JPEG) |

## Settings

| Variable | Default | |
|---|---|---|
| `ADMIN_USER` / `ADMIN_PASSWORD` | `admin` / Coolify-generated | Dashboard login |
| `API_KEY` | Coolify-generated | API key |
| `DEFAULT_PROJECT_NAME` | `API downloads` | Project used when a request doesn't name one |
| `MIN_SECONDS_BETWEEN_DOWNLOADS` | `15` | Pause between downloads |
| `MAX_DOWNLOADS_PER_DAY` | `100` | `0` = no cap |
| `FILE_TTL_HOURS` | `24` | Stored files are deleted after this; `0` = keep |
| `LINK_TTL_HOURS` | `24` | Lifetime of signed links |
| `BROWSER_IDLE_MINUTES` | `10` | Chromium is closed when unused (frees ~400 MB) and starts again on the next request |
| `PUBLIC_BASE_URL` | from request | Set it if links come out with the wrong host |
| `DOWNLOAD_BUTTON_SELECTOR`, `PROJECT_INPUT_SELECTOR`, `CONFIRM_BUTTON_SELECTOR` | auto | Overrides for when Envato changes its page layout (see below) |

## If Envato changes its pages

Item pages and the licence dialog are matched by their visible text and roles: the item's own **Download** button, a project-name field, and an **Add & Download**-style confirm button. If downloads start failing with 502, open `/api/debug/last-failure` to see where it stopped. Then set the matching `*_SELECTOR` variable to a CSS selector for that element, for example `DOWNLOAD_BUTTON_SELECTOR=[data-testid="item-download-button"]`, and redeploy.

## Local development

```bash
python -m venv .venv && .venv/Scripts/pip install -r requirements-dev.txt && .venv/Scripts/scrapling install
# the agent needs ffmpeg and the claude CLI on PATH; locally set INTERNAL_API_URL if not on port 8000
.venv/Scripts/python -m pytest -q          # includes a real-browser test against a local mock of the download flow
DATA_DIR=./data .venv/Scripts/uvicorn app.main:app --reload
# or: cp .env.example .env && docker compose up --build
```
