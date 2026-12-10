"""Settings, read once from the environment."""
import os
from pathlib import Path


def _int(name: str, default: int) -> int:
    raw = os.environ.get(name, "").strip()
    return int(raw) if raw else default


DATA_DIR = Path(os.environ.get("DATA_DIR", "").strip() or "data").resolve()
FILES_DIR = DATA_DIR / "files"
PROFILE_DIR = DATA_DIR / "browser-profile"
STATE_FILE = DATA_DIR / "browser-state.json"
DEBUG_DIR = DATA_DIR / "debug"
LOG_FILE = DATA_DIR / "downloads.jsonl"  # licence record of every download, kept forever

# Auth: the UI uses Basic Auth (ADMIN_USER / ADMIN_PASSWORD); API clients send API_KEY
# as "X-API-Key: <key>" or "Authorization: Bearer <key>". Either works on every /api route.
ADMIN_USER = os.environ.get("ADMIN_USER", "admin").strip() or "admin"
ADMIN_PASSWORD = os.environ.get("ADMIN_PASSWORD", "").strip()
API_KEY = os.environ.get("API_KEY", "").strip()

# Used to build file links. Empty = taken from the incoming request (works behind Coolify's proxy).
PUBLIC_BASE_URL = os.environ.get("PUBLIC_BASE_URL", "").strip().rstrip("/")
if PUBLIC_BASE_URL and "://" not in PUBLIC_BASE_URL:
    PUBLIC_BASE_URL = "https://" + PUBLIC_BASE_URL

# Envato registers every download to a project; this name is used when a request doesn't give one.
DEFAULT_PROJECT_NAME = os.environ.get("DEFAULT_PROJECT_NAME", "").strip() or "API downloads"

# Pacing, so the account is used like one person downloading.
MIN_SECONDS_BETWEEN_DOWNLOADS = _int("MIN_SECONDS_BETWEEN_DOWNLOADS", 15)
MAX_DOWNLOADS_PER_DAY = _int("MAX_DOWNLOADS_PER_DAY", 100)  # 0 = no daily cap

# Load: the browser does one search/view/download at a time. Past MAX_QUEUE requests waiting
# for it, new ones get 429 "busy" at once instead of waiting minutes (the agent's own calls
# are exempt). Identical searches within SEARCH_CACHE_SECONDS are answered from memory.
MAX_QUEUE = _int("MAX_QUEUE", 10)
SEARCH_CACHE_SECONDS = _int("SEARCH_CACHE_SECONDS", 300)  # 0 = no cache
MAX_AGENT_QUEUE = _int("MAX_AGENT_QUEUE", 20)  # agent jobs waiting to start; 0 = no limit

FILE_TTL_HOURS =_int("FILE_TTL_HOURS", 24)  # downloaded files are deleted after this; 0 = keep
LINK_TTL_HOURS = _int("LINK_TTL_HOURS", 24)  # lifetime of signed file links
DOWNLOAD_TIMEOUT_SECONDS = _int("DOWNLOAD_TIMEOUT_SECONDS", 1800)
BROWSER_IDLE_MINUTES = _int("BROWSER_IDLE_MINUTES", 10)  # close Chromium when unused, to free RAM

# Optional CSS/Playwright selector overrides, for when Envato changes its page layout.
# Longest stock video searched for and downloaded, in seconds (0 = any length).
MAX_VIDEO_SECONDS = _int("MAX_VIDEO_SECONDS", 29)
# Items offered in several sizes (4K / 1080p video...): "smallest", "largest", or "default"
# (whatever Envato has selected, usually the largest).
DOWNLOAD_SIZE = os.environ.get("DOWNLOAD_SIZE", "smallest").strip().lower()
if DOWNLOAD_SIZE not in ("smallest", "largest", "default"):
    DOWNLOAD_SIZE = "smallest"
DOWNLOAD_BUTTON_SELECTOR = os.environ.get("DOWNLOAD_BUTTON_SELECTOR", "").strip()
PROJECT_INPUT_SELECTOR = os.environ.get("PROJECT_INPUT_SELECTOR", "").strip()
CONFIRM_BUTTON_SELECTOR = os.environ.get("CONFIRM_BUTTON_SELECTOR", "").strip()

ENVATO_BASE = "https://elements.envato.com"

# ---- review agent (Claude Code CLI, run headless) --------------------------------
# Claude Code reads CLAUDE_CODE_OAUTH_TOKEN (from `claude setup-token`, uses your Claude plan)
# or ANTHROPIC_API_KEY from the environment; nothing here needs to name them.
CLAUDE_BIN = os.environ.get("CLAUDE_BIN", "").strip() or "claude"
CLAUDE_MODEL = os.environ.get("CLAUDE_MODEL", "").strip()  # empty = Claude Code's default model
CLAUDE_EFFORT = os.environ.get("CLAUDE_EFFORT", "").strip()  # low | medium | high | xhigh | max; empty = default
CLAUDE_HOME = os.environ.get("CLAUDE_HOME", "").strip()  # HOME for the CLI; empty = inherit
AGENT_TIMEOUT_SECONDS = _int("AGENT_TIMEOUT_SECONDS", 1200)
AGENT_MAX_TURNS = _int("AGENT_MAX_TURNS", 40)
AGENT_MAX_ITEM_VIEWS = _int("AGENT_MAX_ITEM_VIEWS", 8)  # detailed looks per request
JOBS_DIR = DATA_DIR / "jobs"
# Address the MCP tools use to reach this service from inside the container.
INTERNAL_API_URL = os.environ.get("INTERNAL_API_URL", "").strip() or "http://127.0.0.1:8000"
