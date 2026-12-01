"""Theme-aware access to the Shiori sprites."""

import math

from PySide6.QtCore import QAbstractAnimation, QEasingCurve, QPointF, Qt, QVariantAnimation
from PySide6.QtGui import QColor, QLinearGradient, QPainter, QPixmap
from PySide6.QtWidgets import QWidget

from .theme import asset


POSES = ("stand", "wave", "loupe", "carry", "cheer", "panic", "think")
SHOTS = ("far", "mid", "close")


def shiori(theme_name: str, pose: str, shot: str) -> QPixmap:
    if shot not in SHOTS:
        return QPixmap()
    costume = "day" if theme_name == "day" else "night"
    pose = pose if pose in POSES else "stand"
    return asset(f"shiori-v3/{costume}/{pose}-{shot}.png")


class MascotWidget(QWidget):
    def __init__(self, owner, parent=None):
        super().__init__(parent)
        self.owner = owner

    def refresh_animation(self):
        self._set_animating(self.isVisible() and self.owner.show_mascot and not self.owner.isMinimized())

    def showEvent(self, event):
        super().showEvent(event)
        self.refresh_animation()

    def hideEvent(self, event):
        super().hideEvent(event)
        self._set_animating(False)


class MascotSprite(MascotWidget):
    ENTRANCE_DISTANCE = 24
    FLOAT_DISTANCE = 3

    def __init__(self, owner, pose, height, parent=None, *, clip_bottom=False):
        super().__init__(owner, parent)
        self.pose = pose
        self.sprite_height = height
        self._clip_bottom = clip_bottom
        self._rest_y = 0 if clip_bottom else self.FLOAT_DISTANCE
        self._source_key = None
        self._pixmap = QPixmap()
        self._y = self._rest_y
        self._opacity = 1.0
        self.appearance = QVariantAnimation(self)
        self.appearance.setStartValue(0.0)
        self.appearance.setEndValue(1.0)
        self.appearance.setDuration(260)
        self.appearance.setEasingCurve(QEasingCurve.Type.OutCubic)
        self.appearance.valueChanged.connect(self._appear)
        self.idle = QVariantAnimation(self)
        self.idle.setStartValue(0.0)
        self.idle.setEndValue(1.0)
        self.idle.setDuration(4000)
        self.idle.setLoopCount(-1)
        self.idle.valueChanged.connect(self._float)
        self.appearance.finished.connect(self.idle.start)
        self.setAttribute(Qt.WidgetAttribute.WA_TransparentForMouseEvents)
        self.hide()

    def _set_animating(self, active):
        if not active:
            self.appearance.stop()
            self.idle.stop()
        elif self.appearance.state() == self.idle.state() == QAbstractAnimation.State.Stopped:
            self._appear(0.0)
            self.appearance.start()

    def _appear(self, progress):
        self._opacity = progress
        self._y = self._rest_y + self.ENTRANCE_DISTANCE * (1 - progress)
        self.update()

    def _float(self, progress):
        angle = math.tau * progress
        if self._clip_bottom:
            self._y = self.FLOAT_DISTANCE * (1 - math.cos(angle)) / 2
        else:
            self._y = self.FLOAT_DISTANCE * (1 + math.sin(angle))
        self.update()

    def refresh(self, allowed=True):
        if not (allowed and self.owner.show_mascot):
            self.hide()
            return
        source = shiori(self.owner.theme.name, self.pose, "mid")
        if source.cacheKey() != self._source_key:
            self._source_key = source.cacheKey()
            self._pixmap = source
            if not source.isNull():
                scaled = source.scaledToHeight(self.sprite_height, Qt.TransformationMode.SmoothTransformation)
                if self._clip_bottom and scaled.height() > 18:
                    faded = QPixmap(scaled.size())
                    faded.fill(Qt.GlobalColor.transparent)
                    fp = QPainter(faded)
                    fp.drawPixmap(0, 0, scaled)
                    fp.setCompositionMode(QPainter.CompositionMode.CompositionMode_DestinationIn)
                    grad = QLinearGradient(0, scaled.height() - 18, 0, scaled.height())
                    grad.setColorAt(0, QColor(0, 0, 0, 255))
                    grad.setColorAt(1, QColor(0, 0, 0, 140))
                    fp.fillRect(0, scaled.height() - 18, scaled.width(), 18, grad)
                    fp.end()
                    self._pixmap = faded
                else:
                    self._pixmap = scaled
                padding = 0 if self._clip_bottom else self.ENTRANCE_DISTANCE + self.FLOAT_DISTANCE
                self.setFixedSize(self._pixmap.width(), self.sprite_height + padding)
            self.update()
        self.setVisible(not self._pixmap.isNull())

    def paintEvent(self, event):
        painter = QPainter(self)
        painter.setOpacity(self._opacity)
        painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
        painter.drawPixmap(QPointF(0, self._y), self._pixmap)
