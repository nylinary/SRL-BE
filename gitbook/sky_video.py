"""The map's timeline as a video to keep and share: MP4, 1080×1920, 30 frames a second.

Drawn here and not on the phone: a phone app without its own native code (Expo Go) has no
way to encode a video. The phone sends where the stars stand (the layout is worked out
there, SRL-FE ``mobile/src/lib/sky.ts``); how they lit up is the server's own
(``GraphService.history``). Colours, sizes, halos and the length are those of the app's
``mobile/src/app/(tabs)/map.tsx`` and ``lib/timeline.ts`` — keep them in step.
"""

from __future__ import annotations

import math
import subprocess
import tempfile
import threading
from functools import lru_cache
from pathlib import Path
from typing import NamedTuple

import imageio_ffmpeg
from PIL import Image, ImageDraw

W, H, FPS = 1080, 1920, 30
SCALE = W / 390          # the app's points → pixels, for a phone 390 points wide
MARGIN = 48 * SCALE      # room for the halo of a star at the edge
FLASH = 10               # steps of the timeline a star's first flash takes to fade
HOLD_START, HOLD_END = 0.5, 1.5     # seconds of the dark sky and of the finished one
MAX_STARS = 3000

BG = "#0b0b0d"           # the map is dark in the app's light theme too
UNLIT = "#5a38ba"
FLASH_INK = "#ffd23f"
FRESH_INK = "#a98bff"    # a topic just added
POP, FRESH = 0.5, 1.0    # seconds it takes to come out, and its light to fade

# One at a time: an encode takes every core for a few seconds.
_busy = threading.Lock()


class Star(NamedTuple):
    id: str
    x: float
    y: float
    big: bool
    r: float = 0.0       # it goes round (x, y) this far out (0 = stands still)…
    a: float = 0.0       # …from this angle…
    t: float = 60.0      # …once in this many seconds…
    spin: int = 1        # …clockwise, or the other way at -1


def star_colour(lit: float) -> str:
    if lit <= 0:
        return UNLIT
    t = round(lit * 20) / 20
    dim, yellow = (0x9a, 0x82, 0x2e), (0xff, 0xd2, 0x3f)
    white = (0xff, 0xff, 0xff)
    a, b, k = (dim, yellow, t / 0.7) if t <= 0.7 else (yellow, white, (t - 0.7) / 0.3)
    return "#" + "".join(f"{round(p + (q - p) * k):02x}" for p, q in zip(a, b))


@lru_cache(maxsize=8192)
def _disc(half_px: int, opacity: int, qx: int, qy: int) -> Image.Image:
    """A smooth-edged disc as a mask: radius in half pixels, opacity in percent, moved right
    and down by quarters of a pixel (or the slow orbits would go in jerks)."""
    r = half_px / 2
    size = 2 * math.ceil(r) + 3
    big = Image.new("L", (size * 4, size * 4), 0)
    midx, midy = size * 2 + qx, size * 2 + qy
    ImageDraw.Draw(big).ellipse((midx - r * 4, midy - r * 4, midx + r * 4, midy + r * 4),
                                fill=round(255 * opacity / 100))
    return big.resize((size, size), Image.Resampling.BOX)


def _paint(img: Image.Image, x: float, y: float, r: float, ink: str, opacity: float = 1.0):
    percent = round(opacity * 100)
    if percent <= 0:
        return
    left, top = math.floor(x), math.floor(y)
    mask = _disc(max(1, round(r * 2)), percent, int((x - left) * 4), int((y - top) * 4))
    left, top = left - mask.width // 2, top - mask.height // 2
    img.paste(ink, (left, top, left + mask.width, top + mask.height), mask)


def place(stars: list[Star]) -> list[tuple[float, float, float]]:
    """The stars on the picture, whole orbits included: the whole sky, centred, as large as
    fits. ``(x, y, r)`` in pixels: the middle of the orbit and its radius."""
    x0, x1 = min(s.x - s.r for s in stars), max(s.x + s.r for s in stars)
    y0, y1 = min(s.y - s.r for s in stars), max(s.y + s.r for s in stars)
    k = min((W - 2 * MARGIN) / max(x1 - x0, 1.0), (H - 2 * MARGIN) / max(y1 - y0, 1.0), 2 * SCALE)
    cx, cy = (x1 + x0) / 2, (y1 + y0) / 2
    return [(W / 2 + (s.x - cx) * k, H / 2 + (s.y - cy) * k, s.r * k) for s in stars]


def turned(stars: list[Star], at: list[tuple[float, float, float]],
           seconds: float) -> list[tuple[float, float]]:
    """Where the stars stand after ``seconds`` of going round."""
    out = []
    for star, (x, y, r) in zip(stars, at):
        angle = star.a + star.spin * seconds / star.t * math.tau
        out.append((x + math.cos(angle) * r, y + math.sin(angle) * r) if r else (x, y))
    return out


def popped(age: float) -> float:
    """The size of a topic added ``age`` seconds ago: a little over its own, and back."""
    q = min(1.0, max(0.0, age / POP)) - 1
    return 1 + 2.2 * q ** 3 + 1.2 * q ** 2


def births(added: list[dict], seconds: float) -> dict[str, float]:
    """When in the replay, in seconds, each topic appears: those of a batch one by one."""
    return {t: seconds * (b["from"] + (b["to"] - b["from"]) * 0.9 * i / len(b["topics"]))
            for b in added for i, t in enumerate(b["topics"])}


def spread(added: list[dict], place: float) -> float:
    """How wide the cloud is at ``place`` (0 to 1) on the track, of its full width: like the
    app's ball, in proportion to the cube root of the topics there are."""
    total = sum(len(b["topics"]) for b in added)
    share = 0.0
    for b in added:
        q = min(1.0, max(0.0, (place - b["from"]) / max(b["to"] - b["from"], 1e-9)))
        share += q * q * (3 - 2 * q) * len(b["topics"]) / total
    return share ** (1 / 3) if added else 1.0


def frame(stars: list[Star], at: list[tuple[float, float]], lines: dict[str, list[int]],
          step: float, ages: dict[str, float] | None = None) -> Image.Image:
    """The sky at ``step`` along the timeline (between two steps, in proportion). ``ages`` =
    seconds since each topic was added; one missing from it has always been there."""
    img = Image.new("RGB", (W, H), BG)
    lit = []
    for star, (x, y) in zip(stars, at):
        age = (ages or {}).get(star.id, math.inf)
        if age <= 0:
            continue
        size = popped(age) * SCALE
        r = (6.0 if star.big else 3.0) * size         # the dot: a topic with subtopics twice as wide
        halo = (4.5 if star.big else 3.0) * size      # what its halos grow from
        if age < FRESH:
            _paint(img, x, y, r * (3.6 - 2.2 * (1 - age / FRESH)), FRESH_INK, 0.34 * (1 - age / FRESH))
        line = lines.get(star.id)
        if not line:
            lit.append((x, y, r, 0.0))
            continue
        last = len(line) - 1
        i = min(int(step), last)
        now = line[i] + (line[min(i + 1, last)] - line[i]) * (step - i)
        now /= 100
        lit.append((x, y, r, now if now >= 0.005 else 0.0))
        if now >= 0.005:
            on = i + 1 if line[i] == 0 else i      # the step it lit up at
            while on > 0 and line[on - 1] and i - on <= FLASH:
                on -= 1
            glow = min(1 - (step - on) / FLASH, step - on + 1, (last - step) / FLASH)
            if glow > 0:
                _paint(img, x, y, halo * (3 + 2 * glow), FLASH_INK, glow * 0.45)
        if now >= 0.25:
            _paint(img, x, y, halo * (2 + now * 2), star_colour(now),
                   0.06 + (now - 0.25) * 0.3)
    for x, y, r, now in lit:
        _paint(img, x, y, r, star_colour(now))
    return img


def render(stars: list[Star], history: dict) -> bytes:
    """The whole video of ``GraphService.history``."""
    lines, added, seconds = history["topics"], history["added"], history["seconds"]
    born = births(added, seconds)
    last = max(len(v) for v in lines.values()) - 1
    at = place(stars)
    moving = round(seconds * FPS)
    with _busy, tempfile.TemporaryDirectory() as folder:
        out = Path(folder) / "sky.mp4"
        # The end of the file is written last, so a file, not a pipe (+faststart).
        with subprocess.Popen(
            [imageio_ffmpeg.get_ffmpeg_exe(), "-y", "-loglevel", "error",
             "-f", "rawvideo", "-pix_fmt", "rgb24", "-s", f"{W}x{H}", "-r", str(FPS), "-i", "-",
             "-c:v", "libx264", "-preset", "veryfast", "-crf", "19", "-pix_fmt", "yuv420p",
             "-movflags", "+faststart", str(out)],
            stdin=subprocess.PIPE, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
        ) as ffmpeg:
            try:
                still, end = round(HOLD_START * FPS), round(HOLD_END * FPS)
                for i in range(still + moving + end):      # the orbits never stop
                    now = min(1.0, max(0, i - still + 1) / moving)
                    wide = spread(added, now)
                    where = [(W / 2 + (x - W / 2) * wide, H / 2 + (y - H / 2) * wide, r)
                             for x, y, r in at]
                    ages = {t: now * seconds - s for t, s in born.items()} if now < 1 else None
                    shot = frame(stars, turned(stars, where, i / FPS), lines, last * now, ages)
                    ffmpeg.stdin.write(shot.tobytes())
                ffmpeg.stdin.close()
            except BrokenPipeError:
                pass                      # ffmpeg died: its exit code says so below
        if ffmpeg.returncode != 0:
            raise RuntimeError(f"ffmpeg failed ({ffmpeg.returncode})")
        return out.read_bytes()
