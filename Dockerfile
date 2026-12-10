FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    DATA_DIR=/data \
    PATH=/root/.local/bin:$PATH \
    DISABLE_AUTOUPDATER=1

# ffmpeg: preview frames and waveforms for the review agent; curl: Claude Code installer
RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg curl ca-certificates fonts-dejavu-core \
    && rm -rf /var/lib/apt/lists/*

# Claude Code CLI (native build). Pin a version with --build-arg CLAUDE_CODE_VERSION=x.y.z
ARG CLAUDE_CODE_VERSION=stable
RUN curl -fsSL https://claude.ai/install.sh | bash -s ${CLAUDE_CODE_VERSION} \
    && claude --version

WORKDIR /app
COPY requirements.txt .
RUN pip install -r requirements.txt \
    # Chromium + system libs for Scrapling's browser
    && scrapling install \
    # Scrapling launches through patchright, whose Chromium build can differ from the
    # Playwright one `scrapling install` fetches: install the build patchright expects too.
    && python -m patchright install chromium \
    && rm -rf /var/lib/apt/lists/*

COPY app ./app

VOLUME /data
EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8000/health')"
# Exactly one worker: the browser session, download pacing and agent queue live in this process.
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8000", "--workers", "1", "--proxy-headers", "--forwarded-allow-ips", "*"]
