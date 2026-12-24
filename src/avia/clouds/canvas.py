"""Локальная отрисовка JPEG. Табло шириной 1440 px, остальные карточки — 1350 px."""

from __future__ import annotations

import re
import threading
from functools import lru_cache
from io import BytesIO
from pathlib import Path

try:
    from PIL import Image, ImageDraw, ImageFont, ImageOps
except (ImportError, OSError):
    Image = ImageDraw = ImageFont = ImageOps = None

from .preferences import SKIES

ASSETS = Path(__file__).with_name("assets")
INK, BASE, WHITE = "#101d55", "#0e1947", "#fffef9"
CREAM, SUN, PEACH = "#ffdfae", "#fff2c3", "#ffb99f"
ICE, MIST, STEEL = "#adbfff", "#c9d6ff", "#3e5497"
SCALE = 1.5
MIN_TEXT_SIZE = 29
_FONTS = threading.local()


def px(n: float) -> int:
    return round(n * SCALE)


@lru_cache(maxsize=5)
def cover(mode: str) -> bytes:
    if mode not in SKIES:
        raise ValueError(mode)
    return (ASSETS / f"cover-{mode}.jpg").read_bytes()


@lru_cache(maxsize=5)
def _landscape(mode: str) -> Image.Image:
    if mode not in SKIES:
        raise ValueError(mode)
    with Image.open(ASSETS / f"sky-{mode}.jpg") as sheet:
        return sheet.convert("RGB")


def _make_font(family: str, size: int, weight: int) -> ImageFont.FreeTypeFont:
    f = ImageFont.truetype(str(ASSETS / f"{family}.ttf"), size)
    if family != "PlexMono":
        f.set_variation_by_axes([weight])
    return f


def _font(family: str, size: int, weight: int) -> ImageFont.FreeTypeFont:
    # Не разделяем объекты FreeType между потоками.
    if not hasattr(_FONTS, "get"):
        _FONTS.get = lru_cache(maxsize=96)(_make_font)
    return _FONTS.get(family, size, weight)


def fits_line(value: str, width: int, weight: int) -> bool:
    """Поместится ли строка Golos Text без многоточия при минимальном размере."""
    if ImageFont is None:
        raise RuntimeError("Для отрисовки карточек нужен Pillow")
    return _font("GolosText", px(MIN_TEXT_SIZE), weight).getlength(value) <= px(width)


class Canvas:
    """Каждая картинка получает собственный холст. Время Telegram накладывается справа внизу."""

    def __init__(self, height: int, mode: str, kind: str = "board", *, width: int = 900):
        if Image is None:
            raise RuntimeError("Для отрисовки карточек нужен Pillow")
        self.height = height
        self.img = Image.new("RGB", (px(width), px(height)), BASE)
        self.draw = ImageDraw.Draw(self.img)
        start, end = {"board": (0, 184), "ticket": (184, 418), "alert": (418, 612)}[kind]
        sky = _landscape(mode).crop((0, px(start), px(900), px(end)))
        if sky.width != self.img.width:
            sky = ImageOps.fit(sky, (self.img.width, sky.height), centering=(0.5, 0))
        self.img.paste(sky, (0, 0))
        length = self.img.height - px(end - start)
        if length > 0:
            gradient = Image.new("RGB", (1, 2))
            gradient.putdata([(16, 29, 85), (14, 25, 71)])
            self.img.paste(gradient.resize((self.img.width, length)), (0, px(end - start)))

    def rect(self, x, y, w, h, color, radius=0):
        self.draw.rounded_rectangle((px(x), px(y), px(x + w), px(y + h)), radius=px(radius), fill=color)

    def circle(self, x, y, r, color):
        self.draw.ellipse((px(x - r), px(y - r), px(x + r), px(y + r)), fill=color)

    def line(self, x, y, x1, y1, color=STEEL, width=2):
        self.draw.line((px(x), px(y), px(x1), px(y1)), fill=color, width=px(width))

    def text(self, x, y, value, size, color=WHITE, weight=550, width=825, align="l", family="GolosText") -> float:
        """Подгоняем к отведённой колонке. Слишком длинные значения остаются в «Подробнее»."""
        value = " ".join(str(value).split())[:320]
        if not value:
            return 0
        max_px = px(width)
        size_px = px(size)
        font = _font(family, size_px, weight)

        # В Golos нет символа ⇄. Для него используем второй шрифт, как на родной клавиатуре.
        def pieces():
            return (
                [
                    (chunk, _font("PlexMono", size_px, 700) if chunk == "⇄" else font)
                    for chunk in re.split("(⇄)", value)
                    if chunk
                ]
                if "⇄" in value
                else [(value, font)]
            )

        def measure():
            return sum(f.getlength(s) for s, f in pieces())

        length = measure()
        if length > max_px:
            minimum = px(min(20 if any(symbol in value for symbol in ("₽", "$", "€", "%")) else MIN_TEXT_SIZE, size))
            while size_px > minimum and length > max_px:
                size_px = max(minimum, min(size_px - 1, int(size_px * max_px / length)))
                font = _font(family, size_px, weight)
                length = measure()
        if length > max_px:
            full = value
            a, b = 0, len(full)
            while a < b:
                n = (a + b + 1) // 2
                value = full[:n].rstrip() + "…"
                if measure() <= max_px:
                    a = n
                else:
                    b = n - 1
            value = full[:a].rstrip() + "…"
            length = measure()
        left = px(x) - {"l": 0, "m": length / 2, "r": length}[align]
        for chunk, face in pieces():
            self.draw.text((round(left), px(y)), chunk, font=face, anchor="ls", fill=color)
            left += face.getlength(chunk)
        return length / SCALE

    def label(self, x, y, value, size=28, color=MIST, width=400, align="l"):
        self.text(x, y, value.upper(), size, color, 700, width, align, "PlexMono")

    def clock(self, x, y, value, hot=False):
        for i, digit in enumerate((value or "----").replace(":", "")):
            dx = x + 48 * i + (17 if i >= 2 else 0)
            self.rect(dx, y + 1, 44, 78, "#080f35", 5)
            self.rect(dx, y, 44, 75, "#4054a9" if hot else "#304389", 5)
            self.line(dx + 3, y + 1, dx + 41, y + 1, "#6c7ac6", 1.6)
            self.text(dx + 22, y + 61, digit, 62, SUN if hot else WHITE, 580, 40, "m", "Oswald")
            self.line(dx, y + 38, dx + 44, y + 38, "#10194a", 2.4)
            self.line(dx + 2, y + 41, dx + 42, y + 41, "#5364a9", 1.8)
            for edge in (dx - 1, dx + 41):
                self.rect(edge, y + 34, 4, 8, BASE, 1)
        for cy in (y + 26, y + 51):
            self.circle(x + 102.5, cy, 4.7, WHITE)

    def arrow(self, x, y, width=42, color=ICE):
        self.line(x, y, x + width, y, color, 4)
        for side in (-1, 1):
            self.line(x + width - 11, y + side * 11, x + width, y, color, 4)

    def rail(self, y, stops, *, small=False, color=WHITE):
        """Пересадка показана изгибом, неизвестные сведения — пунктиром."""
        start, end = (266, 620) if small else (70, 830)
        mid = (start + end) / 2
        k, w = (0.45, 4.6) if small else (1, 13)
        if stops == 1:
            points = []
            for n in range(101):
                t = n / 100
                s = max(0, min(1, (0.22 - abs(0.5 - t)) / 0.16))
                points.append((px(start + (end - start) * t), px(y + 61 * k * s * s * (3 - 2 * s))))
            self.draw.line(points, fill=color, width=px(w), joint="curve")
            self.circle(mid, y + 61 * k, 27 * k, CREAM)
            self.circle(mid, y + 61 * k, 13 * k, INK)
        elif stops is None:
            for n in range(34):
                dx = start + (end - start) * n / 34
                self.line(dx, y, dx + (end - start) / 66, y, color, 5 * k)
        elif stops == 0:
            self.line(start, y, mid - 64 * k, y, color, w)
            self.line(mid + 64 * k, y, end, y, color, w)
            plane = (
                (-52, -2),
                (-42, -4),
                (-38, -22),
                (-32, -22),
                (-30, -5),
                (-11, -6),
                (-26, -45),
                (-19, -45),
                (11, -7),
                (33, -7),
                (51, -3),
                (55, 0),
            )
            poly = plane + tuple((x, -v) for x, v in reversed(plane))
            self.draw.polygon([(px(mid + dx * k * 0.91), px(y + dy * k * 0.91)) for dx, dy in poly], fill=CREAM)
        else:
            self.line(start, y, end, y, color, w)
            count = min(stops, 5)
            for j in range(count):
                x = start + (end - start) * (j + 1) / (count + 1)
                self.circle(x, y, 21 * k, CREAM)
                self.circle(x, y, 11 * k, INK)
        for x in (start, end):
            self.circle(x, y, 23 * k, color)
            self.circle(x, y, 11 * k, INK)

    def badge(self, label: str, color: str = CREAM) -> None:
        """Небольшая подпись тарифа/бренда слева внизу (правый угол оставляем под время Telegram)."""
        clean = " ".join(str(label).split())[:36].upper()
        if not clean:
            return
        self.text(38, self.height - 34, clean, 18, color, 500, width=520, family="PlexMono")

    def jpeg(self) -> bytes:
        dest = BytesIO()
        self.img.save(dest, format="JPEG", quality=94, subsampling=0)
        return dest.getvalue()
