"""UI tests for T5 (non-blocking UAC) and T6 (UI details)."""
from __future__ import annotations

import threading
import time
import uuid

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QWidget

from galpanel2.core import domain as D, launchopts, meta, routes, store, translation
from galpanel2.launch import companion as C, process, tracker as T
from galpanel2.ui import route_widgets as RW
from galpanel2.ui.library import FloatingCanvas, SidebarWidget, TagChip
from galpanel2.ui.settings import DEFAULT_TRANSLATOR
from galpanel2.ui.theme import font
from test_routes_ui import FakeCanvasAdapter, _sample_graph_dict, spin
from test_ui import app, wait, window  # noqa: F401


def test_uac_does_not_block_start(window, app, tmp_path, monkeypatch):
    game_dir = tmp_path / "Games" / "UacTest"
    game_dir.mkdir(parents=True)
    (game_dir / "Game.exe").write_bytes(b"MZ")
    db_path = tmp_path / "uac_test.galdb"
    with store.create_library(str(db_path)) as lib:
        with lib.transaction() as c:
            c.execute(
                "INSERT INTO works(id,uuid,title,added_at,updated_at) VALUES(1,?,?,?,?)",
                (str(uuid.uuid4()), "UacGame", D.utc_now(), D.utc_now()),
            )
            c.execute(
                "INSERT INTO copies(id,work_id,kind,path,path_key,exe_relpath,availability,origin,added_at) "
                "VALUES(10,1,'folder',?,?,'Game.exe','ok','scan',?)",
                (str(game_dir), str(game_dir).casefold(), D.utc_now()),
            )
        translation.set_copy_translation(lib, 10, "companion", "")

    class SlowUacBackend:
        def __init__(self):
            self.uac_called = threading.Event()
            self.uac_finished = threading.Event()

        def is_windows(self):
            return True

        def file_exists(self, p):
            return True

        def monotonic(self):
            return 100.0

        def probe_api(self, port, timeout=0.3):
            return False

        def is_process_running(self, exe):
            return False

        def spawn_detached(self, exe, args, cwd):
            err = OSError("elevation required")
            err.winerror = 740
            raise err

        def spawn_elevated(self, exe, args, cwd):
            self.uac_called.set()
            time.sleep(2.0)
            self.uac_finished.set()
            return True

    class FakeProc:
        pid = 2233

        def alive(self):
            return True

        def release(self):
            pass

    be = SlowUacBackend()
    window.companion = C.CompanionManager(backend=be)
    window.settings.data["translator"] = {
        **DEFAULT_TRANSLATOR,
        "enabled": True,
        "exe_path": r"C:\Tools\Luna.exe",
        "allow_uac_prompt": True,
    }

    monkeypatch.setattr(process, "launch", lambda spec: FakeProc())
    monkeypatch.setattr(T, "TICK_SECONDS", 0.05)
    monkeypatch.setattr(window, "confirm_stop_tracking", lambda *a: True)
    spec = launchopts.LaunchSpec(1, 10, r"C:\Games\UacTest\Game.exe", "", r"C:\Games\UacTest")
    monkeypatch.setattr(launchopts, "resolve_launch", lambda _lib, _cid: spec)

    window.open_library_path(str(db_path), select=1)
    wait(app, window)

    started_at = time.monotonic()
    window.start_game(1, 10)
    deadline = started_at + 0.5
    while time.monotonic() < deadline:
        app.processEvents()
        if window.tracker is not None and not window.busy:
            break
        time.sleep(0.01)

    elapsed = time.monotonic() - started_at
    assert elapsed < 0.5, f"start_game took {elapsed:.3f}s"
    assert window.tracker is not None
    assert window.busy is False
    assert window.status.playing.isVisible()
    assert not be.uac_finished.is_set()

    # Wait briefly to verify UAC thread did indeed launch in the background and closing does not wait for it.
    assert be.uac_called.wait(1.0)
    assert window._stop_tracking("close")
    wait(app, window)


def test_detail_chips_not_clipped(window, app, tmp_path):
    db_path = tmp_path / "chips.galdb"
    with store.create_library(str(db_path)) as lib:
        gid = next(g.id for g in meta.list_tag_groups(lib) if g.name == "其他")
        with lib.transaction() as c:
            c.execute(
                "INSERT INTO works(id,uuid,title,developer,notes,hidden,added_at,updated_at) "
                "VALUES(1,?,'标签测试作品','','',0,'2024-01-01','2024-01-01')",
                (str(uuid.uuid4()),),
            )
        bids = [meta.create_brand(lib, f"品牌名称{i}") for i in range(3)]
        tids = [meta.create_tag(lib, f"较长剧情标签{i:02d}", gid) for i in range(12)]
        meta.set_work_meta(lib, 1, 1, bids, tids)

    window.open_library_path(str(db_path))
    wait(app, window)
    window.library_page.open_detail(1)
    app.processEvents()

    facts = window.library_page.detail.facts
    for width in (1280, 1440, 1920):
        window.resize(width, 860)
        for _ in range(8):
            app.processEvents()
        parent_rect = facts.rect()
        chips = [c for c in facts.findChildren(TagChip) if c.isVisible()]
        assert len(chips) == 11  # 10 + "+2"
        for chip in chips:
            assert chip.height() >= chip.sizeHint().height(), f"width={width} chip={chip.text()} height<{chip.sizeHint()}"
            assert parent_rect.contains(chip.geometry()), f"width={width} chip={chip.text()} {chip.geometry()} outside {parent_rect}"

        # Also check expanded state (all 12 chips)
        facts._expand()
        for _ in range(8):
            app.processEvents()
        parent_rect2 = facts.rect()
        chips2 = [c for c in facts.findChildren(TagChip) if c.isVisible()]
        assert len(chips2) == 12
        for chip in chips2:
            assert chip.height() >= chip.sizeHint().height()
            assert parent_rect2.contains(chip.geometry())
        facts.set_tags(facts.ids)


def test_route_empty_state_single_button(window, app, tmp_path):
    db_path = tmp_path / "route_empty.galdb"
    with store.create_library(str(db_path)) as lib:
        with lib.transaction() as c:
            c.execute(
                "INSERT INTO works(id,uuid,title,developer,notes,hidden,added_at,updated_at) "
                "VALUES(1,?,'路线空状态','','',0,'2024-01-01','2024-01-01')",
                (str(uuid.uuid4()),),
            )

    sec = window.library_page.detail.route_section
    sec.set_canvas_factory(FakeCanvasAdapter)
    window.open_library_path(str(db_path))
    wait(app, window)
    window.library_page.open_detail(1)
    app.processEvents()

    assert not sec.fetch_button.isVisible()
    assert sec.empty_bar.isVisible()
    assert sec.empty_fetch_button.isVisible()
    assert sec.empty_fetch_button.width() <= 220

    routes.save_route(window.lib, 1, _sample_graph_dict(), source_kind="manual", source_label="测试")
    window.reload_library(1)
    wait(app, window)
    app.processEvents()

    assert sec.fetch_button.isVisible()
    assert not sec.empty_bar.isVisible()
    assert not sec.empty_fetch_button.isVisible()


def test_brands_page_uses_floating_canvas(window, app, tmp_path):
    db_path = tmp_path / "brands_ui.galdb"
    with store.create_library(str(db_path)) as lib:
        with lib.transaction() as c:
            c.execute(
                "INSERT INTO works(id,uuid,title,developer,notes,hidden,added_at,updated_at) "
                "VALUES(1,?,'厂商页作品','','',0,'2024-01-01','2024-01-01')",
                (str(uuid.uuid4()),),
            )

    window.open_library_path(str(db_path))
    wait(app, window)
    window.show_brands()
    app.processEvents()

    bp = window.brands_page
    assert isinstance(bp.canvas, FloatingCanvas)
    assert isinstance(bp.left_rail, SidebarWidget)
    assert bp.view_title.font().family() == window.library_page.view_title.font().family()
    assert bp.view_title.font().pixelSize() == 17
    assert bp.view_title.font() == window.library_page.view_title.font()
    assert bp.view_title.font().bold() is True
    assert bp.view_title.font() == font("editorial", 17, True)


def test_nav_dock_stable_across_pages(window, app, tmp_path):
    db_path = tmp_path / "nav_stable.galdb"
    with store.create_library(str(db_path)) as lib:
        with lib.transaction() as c:
            c.execute(
                "INSERT INTO works(id,uuid,title,developer,notes,hidden,added_at,updated_at) "
                "VALUES(1,?,'导航稳定性','','',0,'2024-01-01','2024-01-01')",
                (str(uuid.uuid4()),),
            )

    window.open_library_path(str(db_path))
    wait(app, window)

    window.show_library()
    app.processEvents()
    x_lib, w_lib = window.header.nav_dock.x(), window.header.nav_dock.width()

    window.show_brands()
    app.processEvents()
    x_brand, w_brand = window.header.nav_dock.x(), window.header.nav_dock.width()

    window.show_tidy()
    app.processEvents()
    x_tidy, w_tidy = window.header.nav_dock.x(), window.header.nav_dock.width()
    wait(app, window)

    assert abs(x_lib - x_brand) <= 1 and abs(x_lib - x_tidy) <= 1
    assert abs(w_lib - w_brand) <= 1 and abs(w_lib - w_tidy) <= 1


def test_route_saved_after_dialog_closed(window, app, tmp_path, monkeypatch):
    db_path = tmp_path / "save_closed.galdb"
    with store.create_library(str(db_path)) as lib:
        with lib.transaction() as c:
            c.execute(
                "INSERT INTO works(id,uuid,title,developer,notes,hidden,added_at,updated_at) "
                "VALUES(1,?,'关闭续存','','',0,'2024-01-01','2024-01-01')",
                (str(uuid.uuid4()),),
            )

    sec = window.library_page.detail.route_section
    sec.set_canvas_factory(FakeCanvasAdapter)
    window.open_library_path(str(db_path))
    wait(app, window)
    window.library_page.open_detail(1)
    app.processEvents()

    entered_save = threading.Event()
    release_save = threading.Event()
    orig_save_route = routes.save_route

    def slow_save_route(*args, **kwargs):
        entered_save.set()
        release_save.wait(5.0)
        return orig_save_route(*args, **kwargs)

    monkeypatch.setattr(routes, "save_route", slow_save_route)

    sec.open_fetch()
    dlg = sec._fetch_dialog
    assert dlg is not None and dlg.isVisible()
    dlg.raw_edit.setPlainText("选A → 选B → TRUE END")
    dlg.local_compile_button.click()
    spin(app, lambda: dlg.save_button.isEnabled())

    dlg.save_button.click()
    assert entered_save.wait(2.0)

    # User closes dialog while background save is still in progress.
    dlg.close()
    app.processEvents()
    assert dlg._closed

    release_save.set()
    wait(app, window)
    app.processEvents()

    saved = routes.get_route(window.lib, 1)
    assert saved is not None
    assert sec.route is not None and sec.route.work_id == 1
    assert sec.graph_holder.isVisible()
    assert not sec.empty_bar.isVisible()
