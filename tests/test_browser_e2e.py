"""Drives the real headless browser against a local page that mimics Envato's download flow:
Download button -> "which project?" dialog -> confirm -> file. Skipped if Chromium isn't installed."""
import asyncio
import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from app import store
from app.browser import EnvatoBrowser

ITEM_PAGE = """<!doctype html><html><body>
<div class="related" style="height:90px">
  <a href="/other-clip-ZZZZ999" aria-label="Other clip">Other clip</a>
  <button aria-label="Download" data-testid="button-download" style="width:40px;height:20px"
          onclick="document.title='WRONG'"></button>
</div>
<h1>Drone flight</h1>
<button aria-label="Download preview">Preview</button>
<button id="dl">Download</button>
<div id="dlg" role="dialog" style="display:none">
  <p>Which project is this download for?</p>
  <input type="text" id="proj" placeholder="Project name">
  <button id="go">Add &amp; Download</button>
</div>
<script>
document.getElementById('dl').onclick = () => { document.getElementById('dlg').style.display = 'block'; };
document.getElementById('go').onclick = async () => {
  const name = document.getElementById('proj').value;
  if (!name) return;
  const r = await fetch('/api/items/ABCD123/download_and_license.json', {method: 'POST', body: JSON.stringify({projectName: name})});
  const j = await r.json();
  if (MODE === 'navigate') location.href = j.data.attributes.downloadUrl;
};
</script></body></html>"""


def make_server(mode: str, seen: dict):
    class H(BaseHTTPRequestHandler):
        def log_message(self, *a):
            pass

        def _send(self, code, body: bytes, ctype: str, extra=None):
            self.send_response(code)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(body)))
            for k, v in (extra or {}).items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(body)

        def do_GET(self):
            if self.path.startswith("/drone-flight-ABCD123"):
                self._send(200, ITEM_PAGE.replace("MODE", json.dumps(mode)).encode(), "text/html")
            elif self.path.startswith("/files/clip.zip"):
                self._send(200, b"PK-fake-zip", "application/zip",
                           {"Content-Disposition": 'attachment; filename="drone clip.zip"'})
            else:
                self._send(404, b"", "text/plain")

        def do_POST(self):
            n = int(self.headers.get("Content-Length") or 0)
            seen["body"] = json.loads(self.rfile.read(n) or b"{}")
            host = f"http://{self.headers['Host']}"
            self._send(200, json.dumps({"data": {"attributes": {"downloadUrl": f"{host}/files/clip.zip?sig=1"}}}).encode(),
                       "application/json")

    srv = ThreadingHTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    return srv


def _chromium_available() -> bool:
    try:
        from scrapling.fetchers import StealthySession
        with StealthySession(headless=True):
            pass
        return True
    except Exception:
        return False


pytestmark = pytest.mark.skipif(not _chromium_available(), reason="Chromium not installed")


@pytest.mark.parametrize("mode", ["navigate", "json-only"])
def test_download_flow(mode, monkeypatch):
    # "navigate": the page sends the browser to the file (a real browser download).
    # "json-only": the page only receives the file URL; we fetch it ourselves.
    monkeypatch.setattr("app.browser.is_login_url", lambda u: False)
    seen: dict = {}
    srv = make_server(mode, seen)
    url = f"http://127.0.0.1:{srv.server_address[1]}/drone-flight-ABCD123"

    async def run():
        b = EnvatoBrowser()
        try:
            return await b.download("ABCD123", url, "Promo video")
        finally:
            await b.close()

    try:
        meta = asyncio.run(run())
    finally:
        srv.shutdown()
    assert seen.get("body") == {"projectName": "Promo video"}
    assert meta["filename"] == "drone clip.zip"
    assert (store.item_dir("ABCD123") / "drone clip.zip").read_bytes() == b"PK-fake-zip"
    assert store.recent_log(1)[0]["project_name"] == "Promo video"
