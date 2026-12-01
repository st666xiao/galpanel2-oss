"""Shared persistent QWebEngine profile & Cloudflare-tolerant 2DFan page fetcher."""
from __future__ import annotations

from pathlib import Path
import time

from PySide6.QtCore import QObject, QStandardPaths, QTimer, QUrl, Signal
from PySide6.QtWidgets import QApplication

from galpanel2.core import twodfan

_PROFILE = None


def shared_profile():
    """Return the shared persistent QWebEngineProfile('galpanel2-2dfan')."""
    global _PROFILE
    if _PROFILE is None:
        from PySide6.QtWebEngineCore import QWebEngineProfile
        directory = Path(QStandardPaths.writableLocation(QStandardPaths.StandardLocation.AppDataLocation)) / 'webprofile'
        directory.mkdir(parents=True, exist_ok=True)
        _PROFILE = QWebEngineProfile('galpanel2-2dfan', QApplication.instance())
        _PROFILE.setPersistentStoragePath(str(directory))
        _PROFILE.setCachePath(str(directory / 'cache'))
        _PROFILE.setPersistentCookiesPolicy(QWebEngineProfile.PersistentCookiesPolicy.ForcePersistentCookies)
    return _PROFILE


class WebFetcher(QObject):
    """A persistent, unmodified browser session for 2DFan's normal challenge."""
    failed = Signal(str)

    def __init__(self, dialog, browser_area=None, *, on_status=None, on_reveal=None, is_closed=None):
        super().__init__(dialog)
        self.dialog = dialog
        self.browser_area = browser_area if browser_area is not None else getattr(dialog, 'browser_area', None)
        self._on_status = on_status or (lambda msg: dialog.status.setText(msg))
        self._on_reveal = on_reveal or (lambda: dialog.reveal_browser())
        self._is_closed = is_closed or (lambda: bool(getattr(dialog, '_closed', False)))
        self.callback = None
        self.view = None
        self._serial = 0
        self._started = 0
        self._challenge_started = None
        self._reading = False
        self._load_ok = None
        self.timer = QTimer(self)
        self.timer.setInterval(1500)
        self.timer.timeout.connect(self._poll)
        self.deadline = QTimer(self)
        self.deadline.setSingleShot(True)
        self.deadline.timeout.connect(lambda: self._fail('加载 2DFan 页面超时（90 秒）'))

    def _create_view(self):
        if self.view is not None:
            return
        from PySide6.QtWebEngineCore import QWebEnginePage
        from PySide6.QtWebEngineWidgets import QWebEngineView
        profile = shared_profile()
        area = self.browser_area
        self.view = QWebEngineView(area)
        self.view.setPage(QWebEnginePage(profile, self.view))
        self.view.setMinimumHeight(220)
        if area is not None and area.layout() is not None:
            area.layout().addWidget(self.view)
        self.view.loadFinished.connect(self._loaded)
        self.view.loadStarted.connect(self._loading)

    def load(self, url, callback):
        self.cancel()
        self._create_view()
        self.callback = callback
        self._started = time.monotonic()
        self._challenge_started = None
        self._reading = False
        self._load_ok = None
        self.deadline.start(90000)
        self.timer.start()
        self.view.load(QUrl(url))

    def cancel(self):
        self._serial += 1
        self.callback = None
        self.timer.stop()
        self.deadline.stop()
        if self.view is not None:
            self.view.stop()

    def _loading(self):
        self._load_ok = None

    def _loaded(self, ok):
        if not self.callback or self.view.page().isLoading():
            return
        # HTTP 403 may still contain the real Cloudflare verification page.
        # Inspect that HTML before deciding that a failed load is an error.
        self._load_ok = ok
        self._poll()

    def _poll(self):
        if not self.callback or self._reading:
            return
        if time.monotonic() - self._started >= 90:
            self._fail('加载 2DFan 页面超时（90 秒）')
            return
        # Do not parse the previous page while navigation is in progress.
        if self.view.page().isLoading() or self._load_ok is None:
            return
        self._reading = True
        serial = self._serial
        self.view.page().toHtml(lambda html: self._html(serial, html))

    def _html(self, serial, html):
        if serial != self._serial or not self.callback or self._is_closed():
            return
        self._reading = False
        if self._load_ok is None:
            return  # Navigation began while an older toHtml call was pending.
        if twodfan.is_challenge(html):
            if self._challenge_started is None:
                self._challenge_started = time.monotonic()
                self._on_status('2DFan 正在进行人机验证…')
            if time.monotonic() - self._challenge_started >= 20:
                self._on_reveal()
                self._on_status('2DFan 要人机验证，请在下面的网页里点一下')
            return
        if self._load_ok is False:
            self._fail('2DFan 页面加载失败，请检查网络后重试')
            return
        callback = self.callback
        final_url = self.view.url().toString()
        self.callback = None
        self.timer.stop()
        self.deadline.stop()
        callback(final_url, html)

    def _fail(self, message):
        if self.callback:
            self.cancel()
            self.failed.emit(message)
