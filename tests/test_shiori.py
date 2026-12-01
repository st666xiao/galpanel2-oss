import pytest
from PySide6.QtCore import QAbstractAnimation, QEasingCurve, Qt
from PySide6.QtTest import QSignalSpy

from galpanel2.core import store
from galpanel2.ui import theme
from galpanel2.ui.mascot import POSES, SHOTS, shiori
from galpanel2.ui.window import Window
from test_emby_ui import _make_lib, _opened
from test_ui import app  # noqa: F401  (shared fixture)


@pytest.mark.parametrize(("theme_name", "costume"), [("day", "day"), ("night", "night"), ("media", "night")])
def test_shiori_loads_every_pose_and_shot(app, theme_name, costume):
    assert len(POSES) == 7 and len(SHOTS) == 3
    for pose in POSES:
        for shot in SHOTS:
            pixmap = shiori(theme_name, pose, shot)
            assert not pixmap.isNull(), (costume, pose, shot)
            assert pixmap.cacheKey() == theme.asset(f"shiori-v3/{costume}/{pose}-{shot}.png").cacheKey()


@pytest.mark.parametrize("shot", SHOTS)
def test_shiori_unknown_pose_falls_back_to_stand(app, shot):
    assert shiori("media", "unknown", shot).cacheKey() == shiori("night", "stand", shot).cacheKey()


def test_shiori_invalid_shot_and_missing_file_return_null(app, tmp_path, monkeypatch):
    monkeypatch.setattr(theme, "ASSETS", tmp_path)
    monkeypatch.setattr(theme, "_pixmaps", {})
    assert shiori("day", "stand", "unknown").isNull()
    assert shiori("day", "stand", "mid").isNull()


@pytest.fixture
def shiori_window(app, tmp_path, monkeypatch):
    monkeypatch.setenv("GALPANEL2_SETTINGS_DIR", str(tmp_path / "settings"))
    window = Window(theme="media", screenshot_mode=True)
    window.show()
    app.processEvents()
    yield window
    window.close()
    app.processEvents()


@pytest.mark.parametrize(("kind", "pose"), [("info", "stand"), ("done", "cheer"), ("error", "panic")])
def test_notify_shows_round_shiori_avatar(shiori_window, kind, pose):
    window = shiori_window
    window.show_transfer()
    window.notify("测试通知", kind=kind)
    avatar = window.status.avatar
    pixmap = avatar.pixmap()
    assert avatar.isVisible() and (pixmap.width(), pixmap.height()) == (28, 28)
    circle = pixmap.toImage()
    assert circle.pixelColor(0, 0).alpha() == 0
    source = shiori("night", pose, "close").scaled(28, 28, mode=Qt.TransformationMode.SmoothTransformation).toImage()
    assert circle.pixelColor(14, 14) == source.pixelColor(14, 14)

    window.show_mascot = False
    assert avatar.isHidden()
    assert window.status.message.text() == "测试通知"
    assert window.status.layout().contentsMargins().top() == 1


def test_shiori_animation_stops_and_rethemes_with_the_window(shiori_window, app):
    window = shiori_window
    sprite = window.transfer_page.mascot
    advisor = window.transfer_page.adv
    running = QAbstractAnimation.State.Running
    stopped = QAbstractAnimation.State.Stopped
    assert sprite.appearance.duration() == 260
    assert sprite.appearance.easingCurve().type() == QEasingCurve.Type.OutCubic
    assert sprite.idle.duration() == 4000 and sprite.idle.loopCount() == -1
    assert sprite.appearance.state() == sprite.idle.state() == stopped

    appeared = QSignalSpy(sprite.appearance.finished)
    window.show_transfer()
    assert sprite.appearance.state() == running and advisor.timer.isActive()
    assert appeared.wait(1500)
    assert sprite.idle.state() == running
    night_sprite = sprite._pixmap.cacheKey()
    window.toggle_theme()
    assert window.theme.name == "day" and sprite._pixmap.cacheKey() != night_sprite
    assert sprite.appearance.state() == stopped and sprite.idle.state() == running

    window.showMinimized()
    app.processEvents()
    assert sprite.appearance.state() == sprite.idle.state() == stopped
    assert not advisor.timer.isActive()
    window.showNormal()
    app.processEvents()
    assert sprite.appearance.state() == running or sprite.idle.state() == running

    window.hide()
    assert sprite.appearance.state() == sprite.idle.state() == stopped
    assert not advisor.timer.isActive()
    window.show()
    app.processEvents()
    assert sprite.isVisible()
    window.show_mascot = False
    assert sprite.isHidden() and sprite.appearance.state() == sprite.idle.state() == stopped
    assert not advisor.timer.isActive()


def test_detail_shiori_stays_at_the_bottom_while_details_scroll(shiori_window, app, tmp_path):
    path = _make_lib(tmp_path)
    with store.open_library(str(path)) as library, library.transaction() as connection:
        copies = [fr"D:\Fixtures\game-{number}" for number in range(50)]
        connection.executemany(
            "INSERT INTO copies(work_id,source_id,kind,path,path_key,origin,added_at) "
            "VALUES(1,NULL,'folder',?,?,'scan','2020-01-01')",
            [(copy, copy.casefold()) for copy in copies],
        )
    page = _opened(shiori_window, app, path)
    detail = page.detail
    scrollbar = detail.scroll.verticalScrollBar()
    range_changed = QSignalSpy(scrollbar.rangeChanged)
    page.open_detail(1)
    app.processEvents()
    if scrollbar.maximum() == 0:
        assert range_changed.wait(1000)
    assert scrollbar.maximum() > 0
    sprite = detail.mascot
    viewport = detail.scroll.viewport()
    viewport_bottom = viewport.mapTo(detail, viewport.rect().bottomLeft()).y()
    assert sprite.isVisible() and sprite.geometry().bottom() == viewport_bottom

    sprite.appearance.setCurrentTime(sprite.appearance.duration())
    sprite.idle.pause()
    for moment, expected in ((0, 0), (1000, 1.5), (2000, 3), (3000, 1.5)):
        sprite.idle.setCurrentTime(moment)
        assert sprite._y == pytest.approx(expected)

    original_position = sprite.pos()
    scrollbar.setValue(scrollbar.maximum())
    app.processEvents()
    assert sprite.pos() == original_position
    assert detail.copy_folders.mapTo(detail, detail.copy_folders.rect().bottomRight()).y() <= viewport_bottom
    assert detail.copy_folders.mapTo(detail, detail.copy_folders.rect().topRight()).x() < sprite.x()

    description_width = detail.copy_folders.width()
    shiori_window.show_mascot = False
    app.processEvents()
    assert sprite.isHidden() and detail.copy_folders.width() > description_width
    assert scrollbar.maximum() > 0
