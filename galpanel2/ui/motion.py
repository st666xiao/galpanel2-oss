"""Dynamic motion poster assets, layout math, and QtMultimedia player layer."""
from __future__ import annotations

from dataclasses import dataclass
import itertools
import json
import logging
import math
import os

from PySide6.QtCore import Qt, QObject, QTimer, QUrl, Signal
from PySide6.QtGui import QImage
from PySide6.QtMultimedia import QMediaPlayer, QVideoSink

MOTION_SUFFIX = ".motion"
DEFAULT_FOCUS = (0.65, 0.45)
FIRST_FRAME_TIMEOUT_MS = 3000

_log = logging.getLogger("galpanel2.motion")
_LIVE_PLAYERS: set[int] = set()
_PLAYER_SEQ = itertools.count(1)


@dataclass(frozen=True)
class MotionAsset:
    work_id: int
    folder: str
    loop: str
    poster: str
    intro: str | None
    focus: tuple[float, float]
    place: str | None
    title: tuple[float, float, float, float] | None


def _clamp(val: float, lo: float, hi: float) -> float:
    return lo if val < lo else (hi if val > hi else val)


def _is_num(val: object) -> bool:
    return isinstance(val, (int, float)) and not isinstance(val, bool) and math.isfinite(val)


def motion_root(lib_path: str) -> str:
    return str(lib_path) + MOTION_SUFFIX


def find_motion(lib_path: str, work_id: int) -> MotionAsset | None:
    if not lib_path:
        return None
    folder = os.path.abspath(os.path.join(motion_root(lib_path), str(int(work_id))))
    loop = os.path.join(folder, "loop.mp4")
    poster = os.path.join(folder, "poster.jpg")
    try:
        if not (os.path.isfile(loop) and os.path.isfile(poster)):
            return None
        intro_path = os.path.join(folder, "intro.mp4")
        intro = intro_path if os.path.isfile(intro_path) else None
    except OSError:
        return None

    focus = DEFAULT_FOCUS
    place: str | None = None
    title: tuple[float, float, float, float] | None = None

    meta_path = os.path.join(folder, "meta.json")
    try:
        if os.path.isfile(meta_path):
            with open(meta_path, "r", encoding="utf-8") as fh:
                data = json.load(fh)
            if isinstance(data, dict):
                raw_focus = data.get("focus")
                if (
                    isinstance(raw_focus, (list, tuple))
                    and len(raw_focus) == 2
                    and all(_is_num(x) for x in raw_focus)
                ):
                    focus = (
                        _clamp(float(raw_focus[0]), 0.0, 1.0),
                        _clamp(float(raw_focus[1]), 0.0, 1.0),
                    )
                raw_auto = data.get("auto")
                if isinstance(raw_auto, dict):
                    raw_place = raw_auto.get("place")
                    if isinstance(raw_place, str) and raw_place:
                        place = raw_place
                raw_title = data.get("title")
                if (
                    isinstance(raw_title, (list, tuple))
                    and len(raw_title) == 4
                    and all(_is_num(x) for x in raw_title)
                ):
                    title = (
                        _clamp(float(raw_title[0]), 0.0, 1.0),
                        _clamp(float(raw_title[1]), 0.0, 1.0),
                        _clamp(float(raw_title[2]), 0.0, 1.0),
                        _clamp(float(raw_title[3]), 0.0, 1.0),
                    )
    except (OSError, ValueError, TypeError):
        pass

    return MotionAsset(
        work_id=int(work_id),
        folder=folder,
        loop=loop,
        poster=poster,
        intro=intro,
        focus=focus,
        place=place,
        title=title,
    )


def title_in_frame(
    place,
    title,
    cover_w,
    cover_h,
    frame_w=1920,
    frame_h=1080,
) -> tuple[float, float, float, float] | None:
    if title is None or place not in ("banner", "right", "cover"):
        return None
    if not (_is_num(cover_w) and _is_num(cover_h) and cover_w > 0 and cover_h > 0):
        return None
    if not (_is_num(frame_w) and _is_num(frame_h) and frame_w > 0 and frame_h > 0):
        return None
    if not (isinstance(title, (list, tuple)) and len(title) == 4 and all(_is_num(x) for x in title)):
        return None

    tx0, ty0, tx1, ty1 = (float(x) for x in title)
    cw, ch = float(cover_w), float(cover_h)
    fw_f, fh_f = float(frame_w), float(frame_h)

    if place == "banner":
        bh = ch * fw_f / cw
        oy = (fh_f - bh) / 2.0
        x0, x1 = tx0, tx1
        y0 = (oy + ty0 * bh) / fh_f
        y1 = (oy + ty1 * bh) / fh_f
    elif place == "right":
        fw = cw * fh_f / ch
        ox = fw_f - fw
        x0 = (ox + tx0 * fw) / fw_f
        x1 = (ox + tx1 * fw) / fw_f
        y0, y1 = ty0, ty1
    else:  # cover
        s = max(fw_f / cw, fh_f / ch)
        sw, sh = cw * s, ch * s
        x0 = (tx0 * sw - (sw - fw_f)) / fw_f
        x1 = (tx1 * sw - (sw - fw_f)) / fw_f
        y0 = (ty0 * sh - (sh - fh_f) / 2.0) / fh_f
        y1 = (ty1 * sh - (sh - fh_f) / 2.0) / fh_f

    return (
        _clamp(x0, 0.0, 1.0),
        _clamp(y0, 0.0, 1.0),
        _clamp(x1, 0.0, 1.0),
        _clamp(y1, 0.0, 1.0),
    )


def fit_video_rect(
    area_w,
    area_h,
    *,
    mode,
    focus=DEFAULT_FOCUS,
    title=None,
    safe_left=0.0,
    aspect=16 / 9,
    min_scale=0.7,
) -> tuple[float, float, float, float]:
    aw, ah, asp = float(area_w), float(area_h), float(aspect)
    fx, fy = float(focus[0]), float(focus[1])

    use_right = mode == "right"
    if use_right:
        h = ah
        w = h * asp
        if w <= aw:
            x = aw - w
            y = 0.0
        else:
            use_right = False
    if not use_right:
        w = max(aw, ah * asp)
        h = w / asp
        x = _clamp(fx * aw - fx * w, aw - w, 0.0)
        y = _clamp(fy * ah - fy * h, ah - h, 0.0)

    if title is not None and safe_left > 0.0 and title[0] < 0.999:
        right_edge = min(x + w, aw)
        if x + title[0] * w < safe_left:
            need = (right_edge - safe_left) / (1.0 - title[0])
            new_w = max(need, w * min_scale)
            if new_w < w:
                w = new_w
                h = w / asp
                x = right_edge - w
                if h <= ah:
                    y = (ah - h) / 2.0
                else:
                    y = _clamp(fy * ah - fy * h, ah - h, 0.0)

    return (float(x), float(y), float(w), float(h))


def live_player_count() -> int:
    return len(_LIVE_PLAYERS)


class MotionLayer(QObject):
    """Non-blocking muted QtMultimedia video player feeding QImage frames."""

    frameReady = Signal()
    firstFrame = Signal()
    failed = Signal(str)

    def __init__(self, asset: MotionAsset, *, play_intro: bool = False, parent=None):
        super().__init__(parent)
        self.asset = asset
        self._play_intro = bool(play_intro)
        self.phase: str = "intro" if (self._play_intro and asset.intro) else "loop"
        self.has_frame: bool = False
        self._current_image: QImage | None = None
        self._player: QMediaPlayer | None = None
        self._sink: QVideoSink | None = None
        self._player_token: int | None = None
        self._started = False
        self._released = False
        self._failed = False

        self._timeout_timer = QTimer(self)
        self._timeout_timer.setSingleShot(True)
        self._timeout_timer.setTimerType(Qt.TimerType.PreciseTimer)
        self._timeout_timer.timeout.connect(self._on_timeout)

    @property
    def is_playing(self) -> bool:
        return (
            self._player is not None
            and not self._released
            and self._player.playbackState() == QMediaPlayer.PlaybackState.PlayingState
        )

    def current_image(self) -> QImage | None:
        return self._current_image

    def start(self) -> None:
        if self._started or self._released:
            return
        self._started = True

        if not os.path.isfile(self.asset.loop):
            self._fail("missing")
            return

        if self.phase == "intro" and not (self.asset.intro and os.path.isfile(self.asset.intro)):
            self.phase = "loop"

        player = QMediaPlayer(self)
        sink = QVideoSink(self)
        tok = next(_PLAYER_SEQ)
        _LIVE_PLAYERS.add(tok)
        self._player_token = tok
        player.destroyed.connect(lambda _obj=None, t=tok: _LIVE_PLAYERS.discard(t))

        self._player = player
        self._sink = sink

        sink.videoFrameChanged.connect(self._on_frame)
        player.mediaStatusChanged.connect(self._on_media_status)
        player.errorOccurred.connect(self._on_error)
        player.setVideoSink(sink)

        if self.phase == "intro":
            player.setLoops(1)
            player.setSource(QUrl.fromLocalFile(self.asset.intro))
        else:
            player.setLoops(QMediaPlayer.Loops.Infinite)
            player.setSource(QUrl.fromLocalFile(self.asset.loop))

        self._timeout_timer.start(max(0, int(FIRST_FRAME_TIMEOUT_MS)))
        player.play()

    def _switch_to_loop(self) -> None:
        if self._released or self._failed or self._player is None:
            return
        self.phase = "loop"
        if not os.path.isfile(self.asset.loop):
            self._fail("missing")
            return
        self._player.setLoops(QMediaPlayer.Loops.Infinite)
        self._player.setSource(QUrl.fromLocalFile(self.asset.loop))
        if not self.has_frame:
            self._timeout_timer.start(max(0, int(FIRST_FRAME_TIMEOUT_MS)))
        self._player.play()

    def _on_frame(self, frame) -> None:
        if self._released or self._failed or not frame.isValid():
            return
        img = frame.toImage()
        if img.isNull():
            return
        self._current_image = img
        if not self.has_frame:
            self.has_frame = True
            self._timeout_timer.stop()
            self.firstFrame.emit()
        self.frameReady.emit()

    def _on_media_status(self, status) -> None:
        if self._released or self._failed:
            return
        if self.phase == "intro":
            if status == QMediaPlayer.MediaStatus.EndOfMedia:
                self._switch_to_loop()
            elif status == QMediaPlayer.MediaStatus.InvalidMedia:
                _log.warning("Motion intro invalid for work_id=%s, falling back to loop", self.asset.work_id)
                self._switch_to_loop()

    def _on_error(self, error, error_string: str) -> None:
        if self._released or self._failed:
            return
        detail = error_string or getattr(error, "name", str(error))
        if self.phase == "intro":
            _log.warning("Motion intro error for work_id=%s (%s), falling back to loop", self.asset.work_id, detail)
            self._switch_to_loop()
            return
        self._fail(f"error:{detail}")

    def _on_timeout(self) -> None:
        if self._released or self._failed or self.has_frame:
            return
        self._fail("timeout")

    def _fail(self, reason: str) -> None:
        if self._released or self._failed:
            return
        self._failed = True
        self._timeout_timer.stop()
        _log.warning("Motion playback failed for work_id=%s: %s", self.asset.work_id, reason)
        self.failed.emit(reason)
        self.release()

    def pause(self) -> None:
        if self._released or self._player is None:
            return
        self._timeout_timer.stop()
        self._player.pause()

    def resume(self) -> None:
        if self._released or self._player is None:
            return
        if not self.has_frame:
            self._timeout_timer.start(max(0, int(FIRST_FRAME_TIMEOUT_MS)))
        self._player.play()

    def release(self) -> None:
        if self._released:
            return
        self._released = True
        self._timeout_timer.stop()
        self._current_image = None
        if self._player_token is not None:
            _LIVE_PLAYERS.discard(self._player_token)
            self._player_token = None
        player = self._player
        sink = self._sink
        self._player = None
        self._sink = None
        if sink is not None:
            try:
                sink.videoFrameChanged.disconnect(self._on_frame)
            except RuntimeError:
                pass
            sink.deleteLater()
        if player is not None:
            for sig, slot in (
                (player.mediaStatusChanged, self._on_media_status),
                (player.errorOccurred, self._on_error),
            ):
                try:
                    sig.disconnect(slot)
                except RuntimeError:
                    pass
            try:
                player.stop()
                player.setVideoSink(None)
                player.setSource(QUrl())
            except RuntimeError:
                pass
            player.deleteLater()
