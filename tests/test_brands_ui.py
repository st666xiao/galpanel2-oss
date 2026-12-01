"""Phase 3 tests: BrandsPage, header navBrands + unread dot, Radar, Wishlist, ExternalWorkDialog."""
import json
from pathlib import Path
import uuid

import pytest
from PySide6.QtCore import Qt
from PySide6.QtTest import QTest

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

PNG = b"\x89PNG\r\n\x1a\n" + b"brand-ui-thumb"


@pytest.fixture
def brands_lib(tmp_path):
    path = tmp_path / "brands.galdb"
    with store.create_library(str(path)) as lib:
        with lib.transaction() as c:
            c.execute(
                "INSERT INTO works(id,uuid,title,developer,hidden,added_at,updated_at) "
                "VALUES(1,?,'Local Work A','',0,'2024-01-01','2024-01-01')",
                (str(uuid.uuid4()),),
            )
            c.execute(
                "INSERT INTO works(id,uuid,title,developer,hidden,added_at,updated_at) "
                "VALUES(2,?,'Local Work B','',0,'2024-01-01','2024-01-01')",
                (str(uuid.uuid4()),),
            )
        rec = R.Record(
            site="vndb",
            site_id="v10",
            url="https://vndb.org/v10",
            title="Local Work A",
            translated_title=None,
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
        b_ens = M.find_brand(lib, "Ensemble").id
        b_other = M.create_brand(lib, "OtherStudio", ["アザー"])
        M.set_work_meta(lib, 2, 1, [b_other], [])
        REC.set_brand_follow(lib, b_ens, True)
        with lib.transaction() as c:
            # Make follow timestamp older than cached new item's first_seen_at -> unread!
            c.execute(
                "UPDATE brand_follows SET followed_at='2020-01-01T00:00:00Z', "
                "last_seen_at='2020-01-01T00:00:00Z'"
            )
        cache = DC.DiscoverCache(str(path), lib.uuid, readonly=False)
        cache.upsert_items([
            DC.CatalogEntry(
                site="vndb",
                site_id="v99",
                url="https://vndb.org/v99",
                title="Ensemble New Game",
                translated_title="新锐作品",
                release_date="2026-09-10",
                summary="Cached summary",
                cover_url="https://t.vndb.org/99.png",
                brands=(DC.CatalogBrand("p10", "Ensemble", M.name_key("Ensemble")),),
                tags=(DC.CatalogTag("g500", "Hypnosis", 1.0),),
            ),
            DC.CatalogEntry(
                site="dlsite",
                site_id="RJ888888",
                url="https://www.dlsite.com/maniax/work/=/product_id/RJ888888.html",
                title="Other Studio DL",
                release_date="2025-11-11",
                brands=(DC.CatalogBrand(None, "OtherStudio", M.name_key("OtherStudio")),),
            ),
        ])
        cache.save_thumb("vndb", "v99", PNG)
    return path, b_ens, b_other


def test_brands_page_offline_radar_wishlist_and_external_dialog(
    window, app, brands_lib, tmp_path, monkeypatch
):
    path, b_ens, b_other = brands_lib
    rules = tmp_path / "rules.json"
    rules.write_text(json.dumps({"rules": []}), encoding="utf-8")
    monkeypatch.setenv("GALPANEL2_FAKE_SITES", str(rules))

    def forbidden(*a, **k):
        raise AssertionError("Real network call forbidden during offline browsing")

    monkeypatch.setattr(S.UrllibTransport, "request", forbidden)

    window.open_library_path(str(path))
    wait(app, window)
    window.resize(1440, 860)
    app.processEvents()

    # Header shows navBrands and unread red dot!
    assert window.header.navBrands.isVisible() and window.header.navBrands.text() == "厂商"
    assert window.header.navBrands.dot is True

    # Click navBrands -> enters BrandsPage, selects Ensemble, shows 1 local & 1 external!
    QTest.mouseClick(window.header.navBrands, Qt.MouseButton.LeftButton)
    app.processEvents()
    assert window.screen == "brands"
    bp = window.brands_page
    assert bp.unread_radar_count() == 1
    assert "新作动态 (1)" in bp.tab_radar.text()

    bp.select_brand(b_ens)
    app.processEvents()
    local_cards = bp.local_grid.findChildren(RecCard)
    ext_cards = bp.ext_grid.findChildren(RecCard)
    assert [c.item.work_id for c in local_cards] == [1]
    assert [c.item.site_id for c in ext_cards] == ["v99"]
    assert ext_cards[0].item.is_new is True

    # Search by alias finds OtherStudio
    bp.brand_search.setText("アザー")
    app.processEvents()
    assert bp.brand_list.count() == 1
    assert bp.brand_list.item(0).data(Qt.ItemDataRole.UserRole) == b_other
    bp.brand_search.clear()
    app.processEvents()

    # Switch to Radar tab and mark all read -> dot disappears
    QTest.mouseClick(bp.tab_radar, Qt.MouseButton.LeftButton)
    app.processEvents()
    radar_cards = bp.radar_grid.findChildren(RecCard)
    assert [c.item.site_id for c in radar_cards] == ["v99"]
    QTest.mouseClick(bp.radar_mark_all_btn, Qt.MouseButton.LeftButton)
    wait(app, window)
    assert bp.unread_radar_count() == 0
    assert window.header.navBrands.dot is False

    # ExternalWorkDialog opens offline, toggles wishlist, and updates Wishlist tab
    opened_urls = []
    monkeypatch.setattr(window, "open_external", opened_urls.append)
    radar_cards = bp.radar_grid.findChildren(RecCard)
    dlg = ExternalWorkDialog(window, radar_cards[0].item)
    dlg.show()
    app.processEvents()
    QTest.mouseClick(dlg.open_url_button, Qt.MouseButton.LeftButton)
    assert opened_urls == ["https://vndb.org/v99"]

    QTest.mouseClick(dlg.wishlist_button, Qt.MouseButton.LeftButton)
    wait(app, window)
    assert "已想玩" in dlg.wishlist_button.text()
    dlg.close()

    QTest.mouseClick(bp.tab_wishlist, Qt.MouseButton.LeftButton)
    app.processEvents()
    wish_cards = bp.wishlist_grid.findChildren(RecCard)
    assert [c.item.site_id for c in wish_cards] == ["v99"]

    # Dismissing removes from recommendations & radar
    dlg2 = ExternalWorkDialog(window, wish_cards[0].item)
    dlg2.show()
    app.processEvents()
    QTest.mouseClick(dlg2.dismiss_button, Qt.MouseButton.LeftButton)
    wait(app, window)
    assert bp.wishlist_grid.findChildren(RecCard) == []
    assert bp.radar_grid.findChildren(RecCard) == []

    # Clicking local card jumps back to library detail page
    bp.set_tab("brands")
    bp.select_brand(b_ens)
    app.processEvents()
    local_cards = bp.local_grid.findChildren(RecCard)
    QTest.mouseClick(local_cards[0], Qt.MouseButton.LeftButton)
    app.processEvents()
    assert window.screen == "library"
    assert window.library_page.detail_open() and window.library_page.detail.work.id == 1

    # Zero network requests made at any point!
    assert not Path(str(rules) + ".log").exists()
