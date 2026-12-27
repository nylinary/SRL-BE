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

BG = {"dark": "#0b0b0d", "light": "#ffffff"}
UNLIT = "#7c4dff"
RING = "#5b3fd6"
FLASH_INK = {"dark": "#ffd23f", "light": "#ffbf1f"}

# One at a time: an encode takes every core for a few seconds.
_busy = threading.Lock()


class Star(NamedTuple):
    id: str
    x: float
    y: float
    big: bool


def replay_seconds(stars: int) -> float:
    return min(10.0, max(1.5, 0.8 * math.sqrt(stars)))


def star_colour(lit: float, theme: str) -> str:
    if lit <= 0:
        return UNLIT
    t = round(lit * 20) / 20
    dim, yellow = (0x9a, 0x82, 0x2e), (0xff, 0xd2, 0x3f)
    end = (0xff, 0xec, 0xa0) if theme == "light" else (0xff, 0xff, 0xff)
    a, b, k = (dim, yellow, t / 0.7) if t <= 0.7 else (yellow, end, (t - 0.7) / 0.3)
    return "#" + "".join(f"{round(p + (q - p) * k):02x}" for p, q in zip(a, b))


@lru_cache(maxsize=4096)
def _disc(half_px: int, opacity: int) -> Image.Image:
    """A smooth-edged disc as a mask: radius in half pixels, opacity in percent."""
    r = half_px / 2
    size = 2 * math.ceil(r) + 1
    big = Image.new("L", (size * 4, size * 4), 0)
    mid = size * 2
    ImageDraw.Draw(big).ellipse((mid - r * 4, mid - r * 4, mid + r * 4, mid + r * 4),
                                fill=round(255 * opacity / 100))
    return big.resize((size, size), Image.Resampling.BOX)


def _paint(img: Image.Image, x: float, y: float, r: float, ink: str, opacity: float = 1.0):
    percent = round(opacity * 100)
    if percent <= 0:
        return
    mask = _disc(max(1, round(r * 2)), percent)
    half = mask.width // 2
    img.paste(ink, (round(x) - half, round(y) - half,
                    round(x) - half + mask.width, round(y) - half + mask.height), mask)


def place(stars: list[Star]) -> list[tuple[float, float]]:
    """The stars on the picture: the whole sky, centred, as large as fits."""
    xs, ys = [s.x for s in stars], [s.y for s in stars]
    w, h = max(xs) - min(xs), max(ys) - min(ys)
    k = min((W - 2 * MARGIN) / max(w, 1.0), (H - 2 * MARGIN) / max(h, 1.0), 2 * SCALE)
    cx, cy = (max(xs) + min(xs)) / 2, (max(ys) + min(ys)) / 2
    return [(W / 2 + (s.x - cx) * k, H / 2 + (s.y - cy) * k) for s in stars]


def frame(stars: list[Star], at: list[tuple[float, float]], lines: dict[str, list[int]],
          step: float, theme: str) -> Image.Image:
    """The sky at ``step`` along the timeline (between two steps, in proportion)."""
    img = Image.new("RGB", (W, H), BG[theme])
    lit = []
    for star, (x, y) in zip(stars, at):
        r = (6.0 if star.big else 3.0) * SCALE         # the dot: a topic with subtopics twice as wide
        halo = (4.5 if star.big else 3.0) * SCALE      # what its halos grow from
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
                _paint(img, x, y, halo * (3 + 2 * glow), FLASH_INK[theme], glow * 0.45)
        if now >= 0.25:
            _paint(img, x, y, halo * (2 + now * 2), star_colour(now, theme),
                   0.06 + (now - 0.25) * 0.3)
    for x, y, r, now in lit:
        if theme == "light":
            _paint(img, x, y, r + SCALE / 2, RING)
            _paint(img, x, y, r - SCALE / 2, star_colour(now, theme))
        else:
            _paint(img, x, y, r, star_colour(now, theme))
    return img


def render(stars: list[Star], lines: dict[str, list[int]], theme: str) -> bytes:
    """The whole video. ``lines`` = ``history()["topics"]``."""
    last = max(len(v) for v in lines.values()) - 1
    at = place(stars)
    moving = round(replay_seconds(len(lines)) * FPS)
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
                first = frame(stars, at, lines, 0, theme).tobytes()
                for _ in range(round(HOLD_START * FPS)):
                    ffmpeg.stdin.write(first)
                for i in range(1, moving + 1):
                    shot = frame(stars, at, lines, last * i / moving, theme).tobytes()
                    ffmpeg.stdin.write(shot)
                for _ in range(round(HOLD_END * FPS)):
                    ffmpeg.stdin.write(shot)
                ffmpeg.stdin.close()
            except BrokenPipeError:
                pass                      # ffmpeg died: its exit code says so below
        if ffmpeg.returncode != 0:
            raise RuntimeError(f"ffmpeg failed ({ffmpeg.returncode})")
        return out.read_bytes()
