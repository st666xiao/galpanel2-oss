"""Turns one cover into loop.mp4 + poster.jpg + meta.json inside a temp folder.

Runs in its own short-lived process (see ``worker_main``) so a stuck or crashing video
encoder can neither freeze nor take down the library window. It never touches the
library; the window moves the finished folder into place.
"""
from __future__ import annotations

from datetime import date
import json
import os
from pathlib import Path
import struct
import sys
import time

from galpanel2 import __version__
from galpanel2.core.motion_files import GENERATED_SOURCE
from .motion_render import FPS, FRAMES, HEIGHT, WIDTH, CoverError, MotionScene, load_cover

WORKER_FLAG = "--motion-worker"
RESULT_NAME = "result.json"
SEND_LIMIT_S = 90.0
FLUSH_STALL_S = 2.0
STOP_LIMIT_S = 20.0
DECODE_LIMIT_S = 10.0
MAX_BYTES = 15 * 1024 * 1024


class GenerateError(Exception):
    def __init__(self, code: str, detail: str = ""):
        super().__init__(detail or code)
        self.code = code
        self.detail = detail


# ------------------------------------------------------------------ MP4 checks
def _boxes(data: bytes, start: int, end: int):
    pos = start
    while pos + 8 <= end:
        size, kind = struct.unpack_from(">I4s", data, pos)
        head = 8
        if size == 1:
            if pos + 16 > end:
                return
            size, head = struct.unpack_from(">Q", data, pos + 8)[0], 16
        elif size == 0:
            size = end - pos
        if size < head or pos + size > end:
            return
        yield kind, pos + head, pos + size
        pos += size


def _find(data: bytes, start: int, end: int, *path):
    for kind, a, b in _boxes(data, start, end):
        if kind == path[0]:
            return (a, b) if len(path) == 1 else _find(data, a, b, *path[1:])
    return None


def probe_mp4(path) -> dict:
    """Tracks of an MP4 as {"video": [{codec, width, height, frames, ms}], "other": n}.

    Raises ValueError when the file was never finished (no index) or is not an MP4.
    """
    with open(path, "rb") as fh:
        fh.seek(0, os.SEEK_END)
        total, pos, moov = fh.tell(), 0, None
        while pos + 8 <= total:
            fh.seek(pos)
            head = fh.read(16)
            size, kind = struct.unpack_from(">I4s", head)
            skip = 8
            if size == 1 and len(head) == 16:
                size, skip = struct.unpack_from(">Q", head, 8)[0], 16
            elif size == 0:
                size = total - pos
            if size < skip or pos + size > total:
                break
            if kind == b"moov":
                fh.seek(pos + skip)
                moov = fh.read(size - skip)
            pos += size
    if not moov:
        raise ValueError("no moov")
    out = {"video": [], "other": 0}
    try:
        for kind, a, b in _boxes(moov, 0, len(moov)):
            if kind != b"trak":
                continue
            mdia = _find(moov, a, b, b"mdia")
            hdlr = _find(moov, *mdia, b"hdlr")
            if moov[hdlr[0] + 8:hdlr[0] + 12] != b"vide":
                out["other"] += 1
                continue
            mdhd = _find(moov, *mdia, b"mdhd")
            if moov[mdhd[0]] == 1:
                scale, ticks = struct.unpack_from(">IQ", moov, mdhd[0] + 20)
            else:
                scale, ticks = struct.unpack_from(">II", moov, mdhd[0] + 12)
            stbl = _find(moov, *mdia, b"minf", b"stbl")
            stsd = _find(moov, *stbl, b"stsd")
            stts = _find(moov, *stbl, b"stts")
            entries = struct.unpack_from(">I", moov, stts[0] + 4)[0]
            frames = sum(struct.unpack_from(">I", moov, stts[0] + 8 + 8 * i)[0] for i in range(entries))
            codec = moov[stsd[0] + 12:stsd[0] + 16].decode("latin-1")
            width, height = struct.unpack_from(">HH", moov, stsd[0] + 40)
            out["video"].append({"codec": codec, "width": width, "height": height, "frames": frames,
                                 "ms": round(1000 * ticks / scale) if scale else 0})
    except (TypeError, struct.error, IndexError) as exc:
        raise ValueError(f"unreadable index: {exc}") from exc
    return out


def check_mp4(path, frames: int = FRAMES) -> dict:
    """The only video track of a finished clip; GenerateError("verify_failed") otherwise."""
    try:
        info = probe_mp4(path)
        size = os.path.getsize(path)
    except (OSError, ValueError) as exc:
        raise GenerateError("verify_failed", str(exc)) from exc
    if len(info["video"]) != 1 or info["other"]:
        raise GenerateError("verify_failed", f"tracks {len(info['video'])}+{info['other']}")
    track = info["video"][0]
    want_ms = round(1000 * frames / FPS)
    if (track["codec"] not in ("avc1", "avc3") or (track["width"], track["height"]) != (WIDTH, HEIGHT)
            or track["frames"] != frames or abs(track["ms"] - want_ms) > 40):
        raise GenerateError("verify_failed", json.dumps(track))
    if size > MAX_BYTES:
        raise GenerateError("verify_failed", f"{size} bytes")
    return {**track, "bytes": size}


# ------------------------------------------------------------------ Qt pieces
def _wait(check, limit: float) -> bool:
    from PySide6.QtCore import QEventLoop, QTimer
    if check():
        return True
    loop = QEventLoop()
    end = time.monotonic() + limit
    timer = QTimer()
    timer.setInterval(15)
    timer.timeout.connect(lambda: (check() or time.monotonic() > end) and loop.quit())
    timer.start()
    loop.exec()
    timer.stop()
    return bool(check())


def h264_available() -> bool:
    from PySide6.QtMultimedia import QMediaFormat
    fmt = QMediaFormat(QMediaFormat.FileFormat.MPEG4)
    return QMediaFormat.VideoCodec.H264 in fmt.supportedVideoCodecs(QMediaFormat.ConversionMode.Encode)


def encode(render, path: str, frames: int = FRAMES) -> None:
    """Write ``frames`` images from ``render(i)`` to ``path`` as silent H.264."""
    from PySide6.QtCore import QSize, QUrl
    from PySide6.QtGui import QImage
    from PySide6.QtMultimedia import (QMediaCaptureSession, QMediaFormat, QMediaRecorder, QVideoFrame,
                                      QVideoFrameFormat, QVideoFrameInput)
    size = QSize(WIDTH, HEIGHT)
    layout = QVideoFrameFormat(size, QVideoFrameFormat.pixelFormatFromImageFormat(QImage.Format.Format_RGB32))
    layout.setStreamFrameRate(FPS)
    source, session, rec = QVideoFrameInput(layout), QMediaCaptureSession(), QMediaRecorder()
    session.setVideoFrameInput(source)
    session.setRecorder(rec)
    kind = QMediaFormat(QMediaFormat.FileFormat.MPEG4)
    kind.setVideoCodec(QMediaFormat.VideoCodec.H264)
    rec.setMediaFormat(kind)
    rec.setOutputLocation(QUrl.fromLocalFile(path))
    rec.setVideoResolution(size)
    rec.setVideoFrameRate(FPS)
    rec.setQuality(QMediaRecorder.Quality.HighQuality)
    rec.setAutoStop(True)  # without it the frame input refuses every frame (Qt 6.11.1)

    state = {"next": 0, "frame": None, "error": None, "busy": False}

    def failed(_error, text):
        state["error"] = text or "recorder error"

    def pump():
        # Rendering happens here and in order; a refused frame is offered again later.
        if state["busy"] or state["error"]:
            return
        state["busy"] = True
        try:
            while state["next"] < frames:
                i = state["next"]
                if state["frame"] is None:
                    frame = QVideoFrame(render(i))
                    frame.setStartTime(i * 1_000_000 // FPS)
                    frame.setEndTime((i + 1) * 1_000_000 // FPS)
                    frame.setStreamFrameRate(FPS)
                    state["frame"] = frame
                if not source.sendVideoFrame(state["frame"]):
                    return
                state["frame"], state["next"] = None, i + 1
        except Exception as exc:  # noqa: BLE001 - reported below, must not escape a Qt slot
            state["error"] = f"{type(exc).__name__}: {exc}"
        finally:
            state["busy"] = False

    rec.errorOccurred.connect(failed)
    source.readyToSendVideoFrame.connect(pump)
    rec.record()
    try:
        # pump() on every check: never depend on one missed ready signal.
        def all_sent():
            pump()
            return state["error"] or state["next"] >= frames

        if not _wait(all_sent, SEND_LIMIT_S):
            raise GenerateError("encode_failed", f"stalled at frame {state['next']}")
        if state["error"]:
            raise GenerateError("encode_failed", state["error"])
        # The recorder counts what it has really written; stop only once it caught up
        # (or stopped moving, in which case the frame check afterwards decides).
        target = 1000 * (frames - 1) / FPS - 1
        seen = {"ms": -1, "at": time.monotonic()}

        def flushed():
            now, ms = time.monotonic(), rec.duration()
            if ms != seen["ms"]:
                seen.update(ms=ms, at=now)
            return state["error"] or ms >= target or now - seen["at"] > FLUSH_STALL_S

        _wait(flushed, STOP_LIMIT_S)
    finally:
        rec.stop()
        stopped = _wait(lambda: rec.recorderState() == QMediaRecorder.RecorderState.StoppedState, STOP_LIMIT_S)
        session.setRecorder(None)
        session.setVideoFrameInput(None)
    if state["error"]:
        raise GenerateError("encode_failed", state["error"])
    if not stopped:
        raise GenerateError("encode_failed", "recorder did not stop")


def decode_ends(path: str, frames: int = FRAMES):
    """Really decode the clip: returns its first frame after also decoding one near the end."""
    from PySide6.QtCore import QUrl
    from PySide6.QtMultimedia import QMediaPlayer, QVideoSink
    player, sink = QMediaPlayer(), QVideoSink()
    got = {"first": None, "last": -1, "error": None}

    def on_frame(frame):
        if not frame.isValid():
            return
        at = frame.startTime() // 1000
        if got["first"] is None and at <= 1000 / FPS:
            image = frame.toImage()
            if not image.isNull():
                got["first"] = image
                return
        got["last"] = max(got["last"], at)

    def on_error(_error, text):
        got["error"] = text or "player error"

    sink.videoFrameChanged.connect(on_frame)
    player.errorOccurred.connect(on_error)
    player.setVideoSink(sink)
    player.setSource(QUrl.fromLocalFile(path))
    player.play()
    try:
        if not _wait(lambda: got["error"] or got["first"] is not None, DECODE_LIMIT_S) or got["error"]:
            raise GenerateError("verify_failed", got["error"] or "first frame not decoded")
        late = int(1000 * frames / FPS * 0.9)
        player.setPosition(late)
        if not _wait(lambda: got["error"] or got["last"] >= late - 200, DECODE_LIMIT_S) or got["error"]:
            raise GenerateError("verify_failed", got["error"] or "last frames not decoded")
    finally:
        sink.videoFrameChanged.disconnect(on_frame)
        player.stop()
        player.setVideoSink(None)
        player.setSource(QUrl())
    return got["first"]


def image_distance(a, b) -> float:
    """Mean per-channel difference (0-255) at thumbnail size."""
    from PySide6.QtCore import Qt
    total = 0
    small = [img.scaled(32, 18, Qt.AspectRatioMode.IgnoreAspectRatio, Qt.TransformationMode.SmoothTransformation)
             for img in (a, b)]
    for y in range(18):
        for x in range(32):
            c, d = small[0].pixelColor(x, y), small[1].pixelColor(x, y)
            total += abs(c.red() - d.red()) + abs(c.green() - d.green()) + abs(c.blue() - d.blue())
    return total / (32 * 18 * 3)


def generate(cover_path: str, folder: str, *, seed: int = 7) -> dict:
    """Fill ``folder`` with a checked clip. GenerateError / CoverError when it cannot."""
    out = Path(folder)
    if not h264_available():
        raise GenerateError("no_encoder")
    scene = MotionScene(load_cover(cover_path), seed=seed)
    loop, poster = out / "loop.mp4", out / "poster.jpg"
    clock = {"render": 0.0}

    def timed(i):
        t = time.monotonic()
        img = scene.render(i)
        clock["render"] += time.monotonic() - t
        return img

    for attempt in (1, 2):
        begin, clock["render"] = time.monotonic(), 0.0
        loop.unlink(missing_ok=True)
        encode(timed, str(loop))
        took = time.monotonic() - begin
        try:
            info = check_mp4(loop)
            break
        except GenerateError:
            if attempt == 2:
                raise
    begin = time.monotonic()
    first = decode_ends(str(loop))
    if image_distance(first, scene.render(0)) > 24:
        raise GenerateError("verify_failed", "decoded picture does not match")
    if not first.convertToFormat(first.Format.Format_RGB32).save(str(poster), "JPG", 92):
        raise GenerateError("write_failed", "poster.jpg")
    look = scene.look
    meta = {"version": 1, "source": GENERATED_SOURCE, "focus": list(look.focus), "made": date.today().isoformat(),
            "tool": f"galpanel2 {__version__}", "auto": {"place": look.place, "particles": look.particles}}
    (out / "meta.json").write_text(json.dumps(meta, ensure_ascii=False), encoding="utf-8")
    return {"encode_s": round(took, 2), "render_s": round(clock["render"], 2),
            "verify_s": round(time.monotonic() - begin, 2), **info}


# ------------------------------------------------------------------ worker process
def _lower_priority() -> None:
    try:
        if sys.platform == "win32":
            import ctypes
            k = ctypes.windll.kernel32
            k.GetCurrentProcess.restype = ctypes.c_void_p
            k.SetPriorityClass.argtypes = (ctypes.c_void_p, ctypes.c_uint32)
            k.SetPriorityClass(k.GetCurrentProcess(), 0x00004000)  # BELOW_NORMAL
        else:
            os.nice(5)
    except (OSError, AttributeError):
        pass


def worker_main(argv) -> int:
    """``--motion-worker <cover> <temp folder> <seed>``; the outcome goes to result.json there,
    because a windowed build has no stdout."""
    cover, folder, seed = argv[0], argv[1], int(argv[2]) if len(argv) > 2 else 7
    _lower_priority()
    if sys.platform == "darwin":
        os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
    from PySide6.QtGui import QGuiApplication
    app = QGuiApplication.instance() or QGuiApplication(sys.argv[:1])  # noqa: F841 - keeps Qt alive
    try:
        result = {"ok": True, **generate(cover, folder, seed=seed)}
    except (GenerateError, CoverError) as exc:
        result = {"ok": False, "code": exc.code, "detail": str(exc)}
    except OSError as exc:
        result = {"ok": False, "code": "write_failed", "detail": str(exc)}
    except Exception as exc:  # noqa: BLE001 - the parent only sees the file
        result = {"ok": False, "code": "encode_failed", "detail": f"{type(exc).__name__}: {exc}"}
    path = Path(folder) / RESULT_NAME
    try:
        path.write_text(json.dumps(result, ensure_ascii=False), encoding="utf-8")
    except OSError:
        return 3
    return 0 if result["ok"] else 1


def run_worker(argv) -> None:
    """Exit hard: multimedia teardown must not turn a finished clip into a crash."""
    code = worker_main(argv)
    for stream in (sys.stdout, sys.stderr):
        if stream is not None:
            try:
                stream.flush()
            except OSError:
                pass
    os._exit(code)
