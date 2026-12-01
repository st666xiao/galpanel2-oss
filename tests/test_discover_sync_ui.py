"""Phase 4 UI tests: offline guarantee, explicit discover sync flows, cancel/close, proxy & cache settings."""
import json
from pathlib import Path
import threading
import time
import uuid

import pytest
from PySide6.QtCore import Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QMessageBox

from galpanel2.core import (
    binding as B,
    discover_cache as DC,
    meta as M,
    recommend as REC,
    records as R,
    sites as S,
    store,
)
from galpanel2.ui.discover_widgets import ExternalWorkDialog, RecCard
from test_ui import app, wait, window  # noqa: F401

PNG = b"\x89PNG\r\n\x1a\n" + b"discover-sync-ui-thumb"


class _FakeClock:
    def __init__(self):
        self.t = 1000.0

    def clock(self):
        return self.t

    def sleep(self, dt):
        self.t += dt


def _make_sync_lib(tmp_path: Path):
    path = tmp_path / "sync_ui.galdb"
    with store.create_library(str(path)) as lib:
        with lib.transaction() as c:
            c.execute(
                "INSERT INTO works(id,uuid,title,developer,hidden,added_at,updated_at) "
                "VALUES(1,?,'Local Base','',0,'2024-01-01','2024-01-01')",
                (str(uuid.uuid4()),),
            )
        rec = R.Record(
            site="vndb",
            site_id="v10",
            url="https://vndb.org/v10",
            title="Local Base",
            translated_title="本地作品",
            alt_titles=(),
            brands=(R.SiteBrand("vndb", "p10", "Ensemble", ("アンサンブル",)),),
            release_date="2023-05-01",
            summary="In library work",
            cover_url=None,
            tags=(R.SiteTag("vndb", "g500", "Hypnosis", "催眠", "ero"),),
            skipped_tags=0,
            extra="",
            complete=True,
            payload="{}",
        )
        B.apply_bind(lib, 1, 1, rec)
        bid = M.find_brand(lib, "Ensemble").id
        t_hyp = M.create_tag(lib, "催眠", 4)
        B.apply_tag_decisions(lib, [B.TagDecision("vndb", "g500", "map", t_hyp)])
        REC.set_brand_follow(lib, bid, True)
        with lib.transaction() as c:
            c.execute(
                "UPDATE brand_follows SET followed_at='2020-01-01T00:00:00Z', "
                "last_seen_at='2020-01-01T00:00:00Z'"
            )
    return path, bid


def _write_fake_rules(tmp_path: Path, *, radar_id: str = "v99", radar_title: str = "Ensemble Fresh Game") -> Path:
    (tmp_path / "thumb.png").write_bytes(PNG)
    rules = [
        {
            "method": "POST",
            "url_prefix": S.VNDB_API,
            "body_contains": '"v1"',
            "json": {"results": [{"id": "v1"}]},
        },
        {
            "method": "POST",
            "url_prefix": S.VNDB_API,
            "body_contains": '"developer"',
            "json": {
                "results": [
                    {
                        "id": "v10",
                        "title": "Local Base",
                        "released": "2023-05-01",
                        "developers": [{"id": "p10", "name": "Ensemble"}],
                        "tags": [{"id": "g500", "name": "Hypnosis", "rating": 2.9, "spoiler": 0}],
                    },
                    {
                        "id": radar_id,
                        "title": radar_title,
                        "titles": [{"lang": "zh-Hans", "title": "站外新作"}],
                        "released": "2026-10-01",
                        "image": {"url": "https://t.vndb.org/radar.png"},
                        "developers": [{"id": "p10", "name": "Ensemble"}],
                        "tags": [{"id": "g500", "name": "Hypnosis", "rating": 2.9, "spoiler": 0}],
                    },
                ]
            },
        },
        {
            "method": "POST",
            "url_prefix": S.VNDB_API,
            "body_contains": "relations.id",
            "json": {
                "results": [
                    {
                        "id": "v10",
                        "relations": [
                            {
                                "id": "v98",
                                "relation": "seq",
                                "relation_official": True,
                                "title": "Sequel From Relation",
                                "released": "2025-11-01",
                                "image": {"url": "https://t.vndb.org/rel.png"},
                                "developers": [{"id": "p77", "name": "SpinDev"}],
                                "tags": [{"id": "g500", "name": "Hypnosis", "rating": 2.8, "spoiler": 0}],
                            }
                        ],
                    }
                ]
            },
        },
        {
            "method": "POST",
            "url_prefix": S.VNDB_API,
            "body_contains": '"tag"',
            "json": {
                "results": [
                    {
                        "id": "v97",
                        "title": "Tag Discovery Work",
                        "released": "2025-08-15",
                        "image": {"url": "https://t.vndb.org/tag.png"},
                        "developers": [{"id": "p88", "name": "TagStudio"}],
                        "tags": [{"id": "g500", "name": "Hypnosis", "rating": 2.9, "spoiler": 0}],
                    }
                ]
            },
        },
        {"method": "GET", "url_prefix": "https://www.dlsite.com/suggest/", "json": []},
        {"method": "GET", "url_prefix": "https://f95zone.to/sam/latest_alpha/", "json": {"msg": {"data": []}}},
        {"method": "GET", "url_prefix": "https://api.bgm.tv/v0/subjects/1", "json": {"id": 1, "type": 4, "name": "Ok"}},
        {"method": "GET", "url_prefix": "https://t.vndb.org/", "body_file": "thumb.png"},
    ]
    rp = tmp_path / "rules.json"
    rp.write_text(json.dumps({"rules": rules}, ensure_ascii=False), encoding="utf-8")
    return rp


def _wait_until(app, cond, timeout=10.0):
    deadline = time.monotonic() + timeout
    while not cond() and time.monotonic() < deadline:
        app.processEvents()
        time.sleep(0.01)
    app.processEvents()
    assert cond()


def test_offline_browsing_and_explicit_work_brand_radar_sync(window, app, tmp_path, monkeypatch):
    lib_path, bid = _make_sync_lib(tmp_path)
    rules = _write_fake_rules(tmp_path)
    log_path = Path(str(rules) + ".log")
    monkeypatch.setenv("GALPANEL2_FAKE_SITES", str(rules))
    clock = _FakeClock()
    monkeypatch.setattr(S, "DEFAULT_LIMITER", S.RateLimiter(clock.clock, clock.sleep))

    def forbidden(*a, **k):
        raise AssertionError("Real network call is forbidden in tests")

    monkeypatch.setattr(S.UrllibTransport, "request", forbidden)

    # 1. Opening library, viewing detail, switching to BrandsPage must remain 100% offline.
    window.open_library_path(str(lib_path))
    wait(app, window)
    window.resize(1440, 860)
    app.processEvents()

    page = window.library_page
    page.open_detail(1)
    app.processEvents()
    QTest.mouseClick(window.header.navBrands, Qt.MouseButton.LeftButton)
    app.processEvents()
    QTest.mouseClick(window.brands_page.tab_radar, Qt.MouseButton.LeftButton)
    app.processEvents()
    assert not log_path.exists()

    # 2. Explicit single-work sync from DetailDiscoverSection fetches relations/brand/tags + thumbs.
    QTest.mouseClick(window.header.navLibrary, Qt.MouseButton.LeftButton)
    app.processEvents()
    page.open_detail(1)
    app.processEvents()
    sec = page.detail.discover_section
    QTest.mouseClick(sec.refresh_button, Qt.MouseButton.LeftButton)
    wait(app, window)

    assert log_path.exists() and log_path.read_text(encoding="utf-8").strip()
    assert window.fatal_error is None
    sec.scope_buttons["external"].click()
    app.processEvents()
    ext_cards = sec.grid.findChildren(RecCard)
    ext_ids = {c.item.site_id for c in ext_cards}
    assert {"v99", "v98", "v97"}.issubset(ext_ids)
    assert "v10" not in ext_ids
    # Thumb was downloaded locally and unreadable badge cleared once cached.
    thumb_dir = Path(str(lib_path) + ".discover_thumbs")
    assert any(thumb_dir.rglob("*.png"))
    # Unread radar dot appears because v99 matched followed brand Ensemble!
    assert window.header.navBrands.dot is True

    # 3. Single-brand sync and radar sync from BrandsPage work explicitly.
    QTest.mouseClick(window.header.navBrands, Qt.MouseButton.LeftButton)
    app.processEvents()
    bp = window.brands_page
    bp.set_tab("brands")
    bp.select_brand(bid)
    app.processEvents()

    # Update rules with a fresh release v100 and trigger brandSyncBtn + radarSyncBtn.
    _write_fake_rules(tmp_path, radar_id="v100", radar_title="Brand Latest Work")
    QTest.mouseClick(bp.sync_brand_btn, Qt.MouseButton.LeftButton)
    wait(app, window)
    ext_brand_ids = {c.item.site_id for c in bp.ext_grid.findChildren(RecCard)}
    assert {"v99", "v100"}.issubset(ext_brand_ids)

    QTest.mouseClick(bp.tab_radar, Qt.MouseButton.LeftButton)
    app.processEvents()
    radar_ids = {c.item.site_id for c in bp.radar_grid.findChildren(RecCard)}
    assert {"v99", "v100"}.issubset(radar_ids)

    # Verify radar card click routes to open_external_work and dialog displays offline
    shown_items = []
    monkeypatch.setattr(window, "open_external_work", shown_items.append)
    QTest.mouseClick(bp.radar_grid.findChildren(RecCard)[0], Qt.MouseButton.LeftButton)
    app.processEvents()
    assert shown_items
    dlg = ExternalWorkDialog(window, shown_items[0])
    dlg.show()
    app.processEvents()
    assert dlg.title_label.text() == shown_items[0].title
    dlg.close()

    _write_fake_rules(tmp_path, radar_id="v101", radar_title="Radar Fresh Release")
    QTest.mouseClick(bp.radar_sync_btn, Qt.MouseButton.LeftButton)
    wait(app, window)
    assert "v101" in {c.item.site_id for c in bp.radar_grid.findChildren(RecCard)}


def test_full_discover_sync_dialog_ttl_cancel_and_safe_close(window, app, tmp_path, monkeypatch):
    lib_path, _bid = _make_sync_lib(tmp_path)
    rules = _write_fake_rules(tmp_path)
    monkeypatch.setenv("GALPANEL2_FAKE_SITES", str(rules))
    clock = _FakeClock()
    monkeypatch.setattr(S, "DEFAULT_LIMITER", S.RateLimiter(clock.clock, clock.sleep))

    window.open_library_path(str(lib_path))
    wait(app, window)

    # Full sync via DiscoverSyncDialog
    window.open_discover_sync()
    app.processEvents()
    dlg = window.discover_dialog
    assert dlg is not None and dlg.isVisible()
    assert "代理：" in dlg.proxy_label.text()

    dlg.chk_force.setChecked(True)
    QTest.mouseClick(dlg.start_btn, Qt.MouseButton.LeftButton)
    wait(app, window)
    assert dlg.status_label.text() == "同步完成"
    assert "新增" in dlg.summary_label.text()
    assert window.discover_runner is None

    # Second run without force -> all tasks within TTL -> clean empty message & buttons reset.
    dlg.chk_force.setChecked(False)
    QTest.mouseClick(dlg.start_btn, Qt.MouseButton.LeftButton)
    wait(app, window)
    assert "有效期内" in dlg.status_label.text()
    assert dlg.start_btn.isEnabled()

    # Slow blocking transport -> test cancel button cleanly stops multi-task sync.
    started = threading.Event()
    calls = 0

    class BlockingTransport:
        def request(self, method, url, headers, body, timeout):
            nonlocal calls
            calls += 1
            started.set()
            deadline = time.monotonic() + 2.5
            while time.monotonic() < deadline:
                runner = window.discover_runner
                if runner is not None and runner._cancel.is_set():
                    break
                time.sleep(0.01)
            return S.Response(200, json.dumps({"results": []}).encode("utf-8"), {})

    monkeypatch.setattr(S, "default_transport", lambda: BlockingTransport())

    dlg.chk_force.setChecked(True)
    QTest.mouseClick(dlg.start_btn, Qt.MouseButton.LeftButton)
    _wait_until(app, started.is_set)
    _wait_until(app, lambda: dlg.cancel_btn.isEnabled())
    QTest.mouseClick(dlg.cancel_btn, Qt.MouseButton.LeftButton)
    wait(app, window)
    assert dlg.status_label.text() == "已取消"
    assert window.discover_runner is None
    assert calls >= 1
    dlg.close()
    app.processEvents()

    # Blocking transport during window.close() shuts down discover_runner safely without hanging.
    started2 = threading.Event()

    class ClosingTransport:
        def request(self, method, url, headers, body, timeout):
            started2.set()
            deadline = time.monotonic() + 2.5
            while time.monotonic() < deadline:
                runner = window.discover_runner
                if runner is not None and runner._cancel.is_set():
                    break
                time.sleep(0.01)
            return S.Response(200, json.dumps({"results": []}).encode("utf-8"), {})

    monkeypatch.setattr(S, "default_transport", lambda: ClosingTransport())
    window.sync_radar_discover()
    _wait_until(app, started2.is_set)
    window.close()
    wait(app, window)
    assert not window.isVisible()
    assert window.lib is None
    assert window.discover_runner is None


def test_settings_dialog_proxy_validation_persistence_probe_and_cache_clear(
    window, app, tmp_path, monkeypatch
):
    lib_path, bid = _make_sync_lib(tmp_path)
    rules = _write_fake_rules(tmp_path)
    monkeypatch.setenv("GALPANEL2_FAKE_SITES", str(rules))
    clock = _FakeClock()
    monkeypatch.setattr(S, "DEFAULT_LIMITER", S.RateLimiter(clock.clock, clock.sleep))
    monkeypatch.setattr(QMessageBox, "question", lambda *a, **k: QMessageBox.StandardButton.Yes)

    # Seed cache items & thumbs first
    with store.open_library(str(lib_path), readonly=True) as lib:
        cache = DC.DiscoverCache(str(lib_path), lib.uuid, readonly=False)
        cache.upsert_items([
            DC.CatalogEntry(
                site="vndb",
                site_id="v99",
                url="https://vndb.org/v99",
                title="Cached Item",
                cover_url="https://t.vndb.org/99.png",
                brands=(DC.CatalogBrand("p10", "Ensemble", M.name_key("Ensemble")),),
            )
        ])
        cache.save_thumb("vndb", "v99", PNG)

    window.open_library_path(str(lib_path))
    wait(app, window)

    d = window.make_settings_dialog()
    d.show()
    app.processEvents()
    assert "已缓存 1 部站外作品" in d.cache_stats_label.text()
    assert "缩略图 1 张" in d.cache_stats_label.text()

    # Reject socks5:// proxy URL without writing proxy.json or mutating settings.json
    settings_path = S.settings_dir() / "settings.json"
    before_settings = settings_path.read_bytes()
    d.proxy_mode.setCurrentIndex(d.proxy_mode.findData("manual"))
    d.proxy_url.setText("socks5://127.0.0.1:1080")
    d.save()
    assert d.isVisible() and "HTTP" in d.message.text()
    assert not S.proxy_config_path().exists()
    assert settings_path.read_bytes() == before_settings

    # Connectivity probe succeeds against FakeTransport
    d.proxy_url.setText("http://127.0.0.1:7890")
    QTest.mouseClick(d.probe_button, Qt.MouseButton.LeftButton)
    wait(app, window)
    assert d.probe_result.isVisible()
    assert "VNDB ✓" in d.probe_result.text()
    assert "DLsite ✓" in d.probe_result.text()

    # Clear thumbs removes thumbnails while preserving catalog item
    QTest.mouseClick(d.clear_thumbs_button, Qt.MouseButton.LeftButton)
    wait(app, window)
    assert "已缓存 1 部站外作品 · 缩略图 0 张" in d.cache_stats_label.text()

    # Clear all cache removes external items while keeping local work & follow
    QTest.mouseClick(d.clear_cache_button, Qt.MouseButton.LeftButton)
    wait(app, window)
    assert "已缓存 0 部站外作品" in d.cache_stats_label.text()
    assert bid in window.library_page.discover.follows

    # Valid manual proxy saves into proxy.json cleanly without polluting settings.json keys
    d.save()
    assert not d.isVisible()
    assert S.read_proxy_config() == ("manual", "http://127.0.0.1:7890")
    saved_settings = json.loads(settings_path.read_text(encoding="utf-8"))
    assert "proxy_mode" not in saved_settings and "proxy_url" not in saved_settings

    # Clicking open_sync_button from a fresh SettingsDialog launches DiscoverSyncDialog
    d2 = window.make_settings_dialog()
    d2.show()
    app.processEvents()
    QTest.mouseClick(d2.open_sync_button, Qt.MouseButton.LeftButton)
    app.processEvents()
    assert not d2.isVisible()
    assert window.discover_dialog is not None and window.discover_dialog.isVisible()
    assert "127.0.0.1:7890" in window.discover_dialog.proxy_label.text()
    window.discover_dialog.close()
