"""Turn previews into images Claude can look at: video frame grids, audio waveforms,
numbered thumbnail sheets of search results."""
import asyncio
import io
import logging
import shutil

import httpx
from PIL import Image, ImageDraw, ImageFont

log = logging.getLogger("envato")

FFMPEG = shutil.which("ffmpeg") or "ffmpeg"
FFPROBE = shutil.which("ffprobe") or "ffprobe"
MAX_IMAGE_BYTES = 4_500_000  # stay well under the API's per-image limit


async def _run(*args: str, timeout: float = 60) -> bytes:
    proc = await asyncio.create_subprocess_exec(*args, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE)
    try:
        out, err = await asyncio.wait_for(proc.communicate(), timeout)
    except asyncio.TimeoutError:
        proc.kill()
        await proc.wait()
        raise RuntimeError(f"{args[0]} timed out")
    if proc.returncode != 0:
        raise RuntimeError(err.decode(errors="replace").strip().splitlines()[-1:] or "ffmpeg failed")
    return out


async def duration(url: str) -> float | None:
    try:
        out = await _run(FFPROBE, "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", url, timeout=30)
        return float(out.decode().strip())
    except Exception as e:
        log.info("ffprobe failed for %s: %s", url, e)
        return None


def _font(size: int):
    try:
        return ImageFont.truetype("DejaVuSans-Bold.ttf", size)
    except OSError:
        return ImageFont.load_default(size)


def _label(img: Image.Image, text: str, size: int = 22) -> None:
    d = ImageDraw.Draw(img)
    font = _font(size)
    box = d.textbbox((0, 0), text, font=font)
    w, h = box[2] - box[0], box[3] - box[1]
    d.rectangle((0, 0, w + 14, h + 12), fill=(0, 0, 0))
    d.text((7, 4), text, fill=(255, 255, 0), font=font)


def _jpeg(img: Image.Image, quality: int = 82) -> bytes:
    buf = io.BytesIO()
    img.convert("RGB").save(buf, "JPEG", quality=quality)
    data = buf.getvalue()
    if len(data) > MAX_IMAGE_BYTES:
        img = img.copy()
        img.thumbnail((img.width // 2, img.height // 2))
        return _jpeg(img, quality - 10)
    return data


def grid(tiles: list[Image.Image], cols: int, tile_w: int, labels: list[str] | None = None) -> bytes:
    """Lay tiles out in a grid, each scaled to tile_w wide and labelled in its corner."""
    scaled = []
    for i, t in enumerate(tiles):
        t = t.convert("RGB")
        h = max(1, round(t.height * tile_w / t.width))
        t = t.resize((tile_w, h))
        if labels:
            _label(t, labels[i])
        scaled.append(t)
    tile_h = max(t.height for t in scaled)
    rows = (len(scaled) + cols - 1) // cols
    sheet = Image.new("RGB", (cols * tile_w + (cols - 1) * 6, rows * tile_h + (rows - 1) * 6), (24, 24, 24))
    for i, t in enumerate(scaled):
        r, c = divmod(i, cols)
        sheet.paste(t, (c * (tile_w + 6), r * (tile_h + 6)))
    return _jpeg(sheet)


async def video_frames(url: str, count: int = 6) -> tuple[bytes | None, float | None]:
    """A labelled grid of frames spread across a video. Returns (jpeg, duration)."""
    dur = await duration(url)
    if not dur:
        return None, None
    times = [dur * (i + 0.5) / count for i in range(count)]

    async def grab(t: float):
        try:
            data = await _run(FFMPEG, "-v", "error", "-ss", f"{t:.2f}", "-i", url, "-frames:v", "1",
                              "-vf", "scale=640:-2", "-f", "image2", "-c:v", "mjpeg", "pipe:1", timeout=45)
            return Image.open(io.BytesIO(data))
        except Exception as e:
            log.info("Frame grab at %.1fs failed: %s", t, e)
            return None

    frames = await asyncio.gather(*(grab(t) for t in times))
    pairs = [(f, t) for f, t in zip(frames, times) if f is not None]
    if not pairs:
        return None, dur
    return grid([f for f, _ in pairs], cols=3, tile_w=640, labels=[f"{t:.1f}s" for _, t in pairs]), dur


async def audio_waveform(url: str) -> tuple[bytes | None, float | None]:
    """Waveform picture of an audio preview (shows dynamics and structure, not sound)."""
    dur = await duration(url)
    try:
        data = await _run(FFMPEG, "-v", "error", "-i", url, "-filter_complex",
                          "aformat=channel_layouts=mono,showwavespic=s=1600x300:colors=0x82b440",
                          "-frames:v", "1", "-f", "image2", "-c:v", "png", "pipe:1", timeout=90)
        img = Image.open(io.BytesIO(data))
        bg = Image.new("RGB", img.size, (16, 16, 16))
        bg.paste(img, mask=img.split()[-1] if img.mode in ("RGBA", "LA") else None)
        if dur:
            _label(bg, f"0s - {dur:.0f}s")
        return _jpeg(bg), dur
    except Exception as e:
        log.info("Waveform failed for %s: %s", url, e)
        return None, dur


async def fetch_image(client: httpx.AsyncClient, url: str) -> Image.Image | None:
    try:
        r = await client.get(url, timeout=20)
        r.raise_for_status()
        img = Image.open(io.BytesIO(r.content))
        img.load()
        return img
    except Exception as e:
        log.info("Image fetch failed for %s: %s", url, e)
        return None


async def thumbnail_sheet(items: list[dict], cols: int = 4) -> bytes | None:
    """Numbered contact sheet of search-result thumbnails (#1, #2, ... in list order)."""
    async with httpx.AsyncClient(follow_redirects=True) as client:
        imgs = await asyncio.gather(*(fetch_image(client, it["thumbnail"]) if it.get("thumbnail") else _none()
                                      for it in items))
    tiles, labels = [], []
    for i, img in enumerate(imgs, 1):
        if img is not None:
            tiles.append(img)
            labels.append(f"#{i}")
    if not tiles:
        return None
    return grid(tiles, cols=cols, tile_w=360, labels=labels)


async def _none():
    return None
