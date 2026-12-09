"""Agent runner and MCP tools, without calling Claude: a fake `claude` script stands in for the CLI."""
import asyncio
import io
import json
import sys
import textwrap

import httpx
import pytest
from PIL import Image

from app import agent, config, media


FAKE_CLAUDE = textwrap.dedent("""
    import json, os, sys
    args = sys.argv[1:]
    cfg = json.load(open(args[args.index("--mcp-config") + 1]))["mcpServers"]["envato"]
    with open(os.environ["FAKE_ARGS_OUT"], "w") as f:
        json.dump({"args": args, "mcp_env": cfg["env"]}, f)
    if os.environ.get("FAKE_MODE") == "download":
        with open(cfg["env"]["ENVATO_JOB_FILE"], "a") as f:
            f.write(json.dumps({"item_id": "ABCD123", "filename": "clip.mp4", "size": 5}) + "\\n")
    result = {"status": os.environ.get("FAKE_STATUS", "downloaded"), "summary": "ok",
              "chosen": {"item_id": "ABCD123", "url": "https://elements.envato.com/x-ABCD123", "title": "X",
                         "score": 8, "reasons": ["fits"], "concerns": []},
              "alternatives": [], "queries_tried": ["city night"]}
    if os.environ.get("FAKE_MODE") == "garbage":
        print("not json at all"); sys.exit(1)
    print(json.dumps({"type": "result", "subtype": "success", "is_error": False, "num_turns": 7,
                      "result": json.dumps(result), "structured_output": result}))
""")


@pytest.fixture
def fake_claude(tmp_path, monkeypatch):
    script = tmp_path / "fake_claude.py"
    script.write_text(FAKE_CLAUDE)
    # agent.command() puts the binary first; run the script through this Python.
    real_command = agent.AgentJobs.command

    def command(self, prompt, mcp_config):
        cmd = real_command(self, prompt, mcp_config)
        return [sys.executable, str(script), *cmd[1:]]

    monkeypatch.setattr(agent.AgentJobs, "command", command)
    monkeypatch.setenv("FAKE_ARGS_OUT", str(tmp_path / "args.json"))
    monkeypatch.setattr(config, "JOBS_DIR", tmp_path / "jobs")
    return tmp_path


def _run_job(**kw):
    async def go():
        jobs = agent.AgentJobs()
        job = jobs.submit(kw.get("brief", "night city drone"), kw.get("category", "video"), "Promo",
                          kw.get("download", True))
        return await jobs.wait(job["id"], 30), jobs

    return asyncio.run(go())


def test_agent_job_downloaded(fake_claude, monkeypatch):
    monkeypatch.setenv("FAKE_MODE", "download")
    job, jobs = _run_job()
    assert job["status"] == "done", job
    assert job["result"]["status"] == "downloaded"
    assert job["download_meta"]["filename"] == "clip.mp4"
    assert job["turns"] == 7
    assert jobs.get(job["id"])["status"] == "done"  # persisted
    seen = json.loads((fake_claude / "args.json").read_text())
    args = seen["args"]
    assert args[args.index("--tools") + 1] == ""
    assert args[args.index("--allowedTools") + 1] == ",".join(agent.TOOLS)
    assert "--strict-mcp-config" in args
    assert json.loads(args[args.index("--json-schema") + 1])["required"]
    assert "night city drone" in args[args.index("-p") + 1]
    assert seen["mcp_env"]["ENVATO_PROJECT_NAME"] == "Promo"
    assert seen["mcp_env"]["ENVATO_MAX_DOWNLOADS"] == "1"
    assert seen["mcp_env"]["ENVATO_API_KEY"] == agent.INTERNAL_KEY


def test_agent_claims_download_without_file(fake_claude, monkeypatch):
    monkeypatch.setenv("FAKE_MODE", "nodownload")
    job, _ = _run_job()
    assert job["result"]["status"] == "picked" and job["download_meta"] is None


def test_agent_review_only(fake_claude, monkeypatch):
    monkeypatch.setenv("FAKE_STATUS", "picked")
    job, _ = _run_job(download=False)
    seen = json.loads((fake_claude / "args.json").read_text())
    assert seen["mcp_env"]["ENVATO_MAX_DOWNLOADS"] == "0"
    assert "Review only" in seen["args"][seen["args"].index("-p") + 1]
    assert job["result"]["status"] == "picked"


def test_agent_cli_failure(fake_claude, monkeypatch):
    monkeypatch.setenv("FAKE_MODE", "garbage")
    job, _ = _run_job()
    assert job["status"] == "failed" and "Claude Code failed" in job["error"]


def test_parse_output_tolerates_noise():
    out = b'warning: something\n{"type":"result","structured_output":{"a":1}}\n'
    assert agent.parse_output(out)["structured_output"] == {"a": 1}
    assert agent.parse_output(b"") is None


def test_grid_labels_and_size():
    tiles = [Image.new("RGB", (1920, 1080), (i * 40, 0, 0)) for i in range(5)]
    data = media.grid(tiles, cols=3, tile_w=320, labels=[f"#{i}" for i in range(1, 6)])
    img = Image.open(io.BytesIO(data))
    assert img.size == (3 * 320 + 12, 2 * 180 + 6)


def test_video_frames_from_real_clip(tmp_path):
    clip = tmp_path / "clip.mp4"
    import subprocess
    try:
        subprocess.run([media.FFMPEG, "-v", "error", "-f", "lavfi", "-i", "testsrc=duration=4:size=640x360:rate=25",
                        "-pix_fmt", "yuv420p", str(clip)], check=True, timeout=60)
    except (OSError, subprocess.SubprocessError):
        pytest.skip("ffmpeg not available")
    sheet, dur = asyncio.run(media.video_frames(str(clip), count=6))
    assert dur == pytest.approx(4, abs=0.1)
    assert Image.open(io.BytesIO(sheet)).size[0] == 3 * 640 + 12


def test_mcp_download_limit(monkeypatch, tmp_path):
    from app import mcp_server
    calls = []

    async def fake_call(method, path, timeout=120, **kw):
        calls.append(path)
        return httpx.Response(200, json={"item_id": "ABCD123", "filename": "a.mp4", "size": 3})

    monkeypatch.setattr(mcp_server, "_call", fake_call)
    monkeypatch.setattr(mcp_server, "MAX_DOWNLOADS", 1)
    monkeypatch.setattr(mcp_server, "JOB_FILE", str(tmp_path / "dl.jsonl"))
    monkeypatch.setitem(mcp_server.state, "downloads", 0)
    first = asyncio.run(mcp_server.download_item("https://elements.envato.com/a-ABCD123"))
    second = asyncio.run(mcp_server.download_item("https://elements.envato.com/b-EFGH456"))
    assert first.startswith("Downloaded") and "limit" in second
    assert calls == ["/api/download"]
    assert json.loads((tmp_path / "dl.jsonl").read_text())["filename"] == "a.mp4"


def test_mcp_view_limit_and_unreachable(monkeypatch):
    from app import mcp_server

    async def unreachable(method, path, timeout=120, **kw):
        return "Error: couldn't reach the Envato service (ConnectError)."

    monkeypatch.setattr(mcp_server, "_call", unreachable)
    monkeypatch.setattr(mcp_server, "MAX_VIEWS", 1)
    monkeypatch.setitem(mcp_server.state, "views", 0)
    out = asyncio.run(mcp_server.view_item("https://elements.envato.com/a-ABCD123"))
    assert "couldn't reach" in out[0] and mcp_server.state["views"] == 0  # failed view isn't counted
    mcp_server.state["views"] = 1
    assert "limit" in asyncio.run(mcp_server.view_item("https://elements.envato.com/a-ABCD123"))[0]
