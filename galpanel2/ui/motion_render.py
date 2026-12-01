"""Draws the frames of a generated motion poster with QPainter only.

The whole cover is one layer: a slow push-in and drift, drifting particles, one sweep of
light and a breathing tint. Every motion is a function of ``u = frame / frames`` with
whole-number cycles, so the frame after the last one is frame 0 and the loop has no seam.
"""
from __future__ import annotations

from dataclasses import dataclass
import math
import os
import random

from PySide6.QtCore import QPointF, QRectF, Qt
from PySide6.QtGui import QColor, QImage, QImageReader, QLinearGradient, QPainter, QRadialGradient

WIDTH, HEIGHT, FPS, FRAMES = 1920, 1080, 30, 240
MIN_COVER = 32
# Camera: 1.2% overscan hides the drift at every edge, then up to 1.8% more push-in.
OVERSCAN, PUSH = 1.012, 0.018
DRIFT_X, DRIFT_Y = 5.0, 4.0
_RGB = QImage.Format.Format_RGB32
_ARGB = QImage.Format.Format_ARGB32_Premultiplied
_SMOOTH = Qt.TransformationMode.SmoothTransformation
_STRETCH = Qt.AspectRatioMode.IgnoreAspectRatio
_PLUS = QPainter.CompositionMode.CompositionMode_Plus


class CoverError(ValueError):
    """The cover cannot be used; ``code`` is "cover_missing", "cover_bad" or "cover_small"."""

    def __init__(self, code: str, detail: str = ""):
        super().__init__(detail or code)
        self.code = code


@dataclass(frozen=True)
class Look:
    place: str              # "right" (full height, right edge) or "banner" (full width)
    particles: str          # dust | sparkle | ember
    color: tuple[int, int, int]
    glow: tuple[int, int, int]
    focus: tuple[float, float]


def load_cover(path: str) -> QImage:
    if not os.path.isfile(path):
        raise CoverError("cover_missing")
    reader = QImageReader(path)
    reader.setDecideFormatFromContent(True)
    reader.setAutoTransform(True)
    image = reader.read()
    if image.isNull():
        raise CoverError("cover_bad", reader.errorString())
    if image.width() < MIN_COVER or image.height() < MIN_COVER:
        raise CoverError("cover_small", f"{image.width()}x{image.height()}")
    flat = QImage(image.size(), _RGB)
    flat.fill(QColor("black"))
    p = QPainter(flat)
    p.drawImage(0, 0, image)
    p.end()
    return flat


def pick_look(cover: QImage) -> Look:
    w, h = cover.width(), cover.height()
    if w / h > 16 / 9 + 0.01:
        place, focus = "banner", (0.5, 0.45)
    else:
        place, focus = "right", (round(1 - 0.5 * (w * HEIGHT / h) / WIDTH, 3), 0.45)
    small = cover.scaled(48, max(1, min(96, round(48 * h / w))), _STRETCH, _SMOOTH)
    total = warm = cool = strong = 0
    light = 0.0
    sat_sum = 0.0
    for y in range(small.height()):
        for x in range(small.width()):
            hue, sat, val, _ = QColor(small.pixel(x, y)).getHsv()
            total += 1
            light += val
            if sat > 70 and val > 60:
                strong += 1
                sat_sum += sat
                warm += hue < 35 or hue > 330
                cool += 170 < hue < 260
    enough = strong > 0.02 * total
    warm_share = warm / strong if enough else 0.0
    cool_share = cool / strong if enough else 0.0
    dark = light / total < 90
    if dark and warm_share > 0.5 and sat_sum / strong > 140:
        return Look(place, "ember", (255, 150, 90), (255, 110, 80), focus)
    if cool_share > 0.35:
        return Look(place, "sparkle", (205, 235, 255), (150, 205, 255), focus)
    if dark:
        return Look(place, "dust", (235, 225, 255), (200, 175, 255), focus)
    return Look(place, "dust", (255, 236, 225), (255, 190, 200), focus)


def _blurred_fill(cover: QImage) -> QImage:
    """The cover filling the frame, strongly blurred and darkened."""
    s = max(WIDTH / cover.width(), HEIGHT / cover.height())
    crop = QRectF((cover.width() - WIDTH / s) / 2, (cover.height() - HEIGHT / s) / 2, WIDTH / s, HEIGHT / s)
    img = cover.copy(crop.toAlignedRect()).scaled(30, 17, _STRETCH, _SMOOTH)
    while img.width() < WIDTH:
        img = img.scaled(min(WIDTH, img.width() * 2), min(HEIGHT, img.height() * 2), _STRETCH, _SMOOTH)
    img = img.scaled(WIDTH, HEIGHT, _STRETCH, _SMOOTH).convertToFormat(_RGB)
    p = QPainter(img)
    p.fillRect(img.rect(), QColor(0, 0, 0, 140))
    p.end()
    return img


def _fade_edges(img: QImage, left: float = 0, top: float = 0, bottom: float = 0) -> None:
    p = QPainter(img)
    p.setCompositionMode(QPainter.CompositionMode.CompositionMode_DestinationIn)
    w, h = img.width(), img.height()
    for size, a, b in ((left, QPointF(0, 0), QPointF(left, 0)), (top, QPointF(0, 0), QPointF(0, top)),
                       (bottom, QPointF(0, h), QPointF(0, h - bottom))):
        if size >= 1:
            g = QLinearGradient(a, b)
            g.setColorAt(0, QColor(0, 0, 0, 0))
            g.setColorAt(1, QColor(0, 0, 0, 255))
            p.fillRect(QRectF(0, 0, w, h), g)
    p.end()


def build_canvas(cover: QImage, place: str) -> QImage:
    """Whole cover, never cropped, on a WIDTH x HEIGHT frame; the rest is a blur of it."""
    canvas = _blurred_fill(cover)
    if place == "banner":
        w, h = WIDTH, max(1, round(cover.height() * WIDTH / cover.width()))
    else:
        w, h = max(1, round(cover.width() * HEIGHT / cover.height())), HEIGHT
    fg = cover.scaled(min(w, WIDTH), min(h, HEIGHT), _STRETCH, _SMOOTH).convertToFormat(_ARGB)
    x, y = WIDTH - fg.width(), (HEIGHT - fg.height()) // 2
    if place == "banner":
        f = min(60, y, fg.height() // 4)
        _fade_edges(fg, top=f, bottom=f)
    else:
        _fade_edges(fg, left=min(50, x, fg.width() // 4))
    p = QPainter(canvas)
    p.drawImage(x, y, fg)
    p.end()
    return canvas


def _vignette() -> QImage:
    img = QImage(WIDTH, HEIGHT, _ARGB)
    img.fill(0)
    p = QPainter(img)
    # An ellipse centred slightly right of the middle, darkest (38%) in the far corners.
    p.translate(WIDTH * 0.62, HEIGHT * 0.55)
    p.scale(WIDTH, HEIGHT)
    g = QRadialGradient(QPointF(0, 0), 0.66)
    for i in range(9):
        r = i / 8
        g.setColorAt(r, QColor(0, 0, 0, round(255 * 0.38 * r * r)))
    p.fillRect(QRectF(-1, -1, 2, 2), g)
    p.end()
    return img


def _sprite(color, sigma: float) -> QImage:
    """A soft dot, drawn at twice its size so it can be placed between pixels."""
    size = 2 * (int(sigma * 8) | 1) + 2
    img = QImage(size, size, _ARGB)
    img.fill(0)
    g = QRadialGradient(QPointF(size / 2, size / 2), size / 2)
    for i in range(13):
        r = i / 12
        a = math.exp(-(r * size / 4) ** 2 / (2 * sigma * sigma)) if i < 12 else 0.0
        g.setColorAt(r, QColor(*color, round(255 * a)))
    p = QPainter(img)
    p.fillRect(img.rect(), g)
    p.end()
    return img


class _Particles:
    COUNT = {"dust": 70, "sparkle": 90, "ember": 110}

    def __init__(self, kind: str, color, seed: int):
        rng = random.Random(seed)
        self.kind = kind
        sizes = rng.choices((1.2, 1.6, 2.2, 3.0, 6.0), (.3, .3, .2, .14, .06), k=self.COUNT[kind])
        self.sprites = {s: _sprite(color, s) for s in sorted(set(sizes))}
        self.items = [(rng.uniform(0.3, 1.05) * WIDTH, rng.random() * HEIGHT, rng.random(), rng.randint(1, 2),
                       size, rng.uniform(10, 40), rng.randint(1, 3), rng.uniform(0.35, 1.0)) for size in sizes]

    def draw(self, p: QPainter, u: float) -> None:
        for x0, y0, phase, cycles, size, amp, wobble, bright in self.items:
            f = (u * cycles + phase) % 1.0
            ang = 2 * math.pi * (u * wobble + phase)
            if self.kind == "ember":
                x = x0 + math.sin(ang) * amp - f * 120
                y = HEIGHT * 1.05 - f * HEIGHT * 1.2
                a = math.sin(math.pi * f) ** 0.6 * bright * (0.6 + 0.4 * math.sin(ang * 3))
            elif self.kind == "sparkle":
                x = x0 + math.sin(ang) * amp * 0.5
                y = y0 - f * 140
                a = math.sin(math.pi * f) ** 2 * bright * (0.5 + 0.5 * math.sin(ang * 4)) ** 2
            else:
                x = x0 + math.sin(ang) * amp
                y = y0 - f * 90
                a = math.sin(math.pi * f) ** 1.5 * bright * 0.7
            if a < 0.004:
                continue
            sprite = self.sprites[size]
            half = sprite.width() / 4
            p.setOpacity(min(1.0, a))
            p.drawImage(QRectF(x - half, y - half, half * 2, half * 2), sprite)
        p.setOpacity(1.0)


class MotionScene:
    def __init__(self, cover: QImage, *, seed: int = 7, frames: int = FRAMES):
        self.look = pick_look(cover)
        self.frames = frames
        self._canvas = build_canvas(cover, self.look.place)
        self._particles = _Particles(self.look.particles, self.look.color, seed)
        self._vignette = _vignette()
        # Zoom around a point near the cover so the least of it is pushed out of frame.
        self._anchor = (WIDTH * (0.75 if self.look.place == "right" else 0.5), HEIGHT * 0.5)

    def render(self, index: int) -> QImage:
        u = (index % self.frames) / self.frames
        a = 2 * math.pi * u
        img = QImage(WIDTH, HEIGHT, _RGB)
        p = QPainter(img)
        p.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
        s = OVERSCAN + PUSH * (0.5 - 0.5 * math.cos(a))
        ax, ay = self._anchor
        p.save()
        p.translate(ax + DRIFT_X * math.sin(a), ay + DRIFT_Y * math.sin(2 * a + 0.6))
        p.scale(s, s)
        p.translate(-ax, -ay)
        p.drawImage(0, 0, self._canvas)
        p.restore()

        full = QRectF(0, 0, WIDTH, HEIGHT)
        r, g, b = self.look.glow
        p.setCompositionMode(_PLUS)
        # One diagonal sweep per loop; it starts and ends well outside the frame.
        gx, gy = 0.8 / WIDTH, 0.35 / HEIGHT
        norm = gx * gx + gy * gy
        pos = u * 2.0 - 0.4
        reach = 0.22
        band = QLinearGradient(QPointF(gx * (pos - reach) / norm, gy * (pos - reach) / norm),
                               QPointF(gx * (pos + reach) / norm, gy * (pos + reach) / norm))
        for i in range(17):
            d = (i / 8 - 1) * reach
            band.setColorAt(i / 16, QColor(r, g, b, round(255 * 0.09 * math.exp(-d * d / 0.006))))
        p.fillRect(full, band)
        p.setCompositionMode(QPainter.CompositionMode.CompositionMode_SourceOver)
        p.fillRect(full, QColor(0, 0, 0, round(255 * 0.03 * (1 - math.sin(a)))))
        p.setCompositionMode(_PLUS)
        p.fillRect(full, QColor(r, g, b, round(255 * 0.025 * (0.5 + 0.5 * math.sin(a + 1)))))
        self._particles.draw(p, u)
        p.setCompositionMode(QPainter.CompositionMode.CompositionMode_SourceOver)
        p.drawImage(0, 0, self._vignette)
        p.end()
        return img
