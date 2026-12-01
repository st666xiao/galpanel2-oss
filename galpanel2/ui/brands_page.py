"""Aggregated Brands page: All Brands / New Release Radar / External Wishlist."""
from __future__ import annotations

from collections import Counter

from PySide6.QtCore import Qt, QSize
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QListWidget,
    QListWidgetItem,
    QScrollArea,
    QSizePolicy,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

from galpanel2.core import meta, recommend, records
from .discover_widgets import CardsGrid, RecCard, _TabPill, _clear_cards_grid
from .library import FloatingCanvas, FrameSurface, SidebarWidget
from .theme import font
from .widgets import Button


class BrandsPage(FrameSurface):
    """Top-level '厂商' page with zero direct DB access (reads LibraryPage projection)."""

    _TAB_TITLES = {
        "brands": "全部厂商",
        "radar": "新作动态",
        "wishlist": "站外想玩",
    }

    def __init__(self, owner):
        super().__init__(owner)
        self.owner = owner
        self.active_tab = "brands"
        self.brand_filter = "all"
        self.selected_brand_id: int | None = None
        self._radar_items: list[recommend.RecItem] = []
        self._wishlist_items: list[recommend.RecItem] = []
        self._unread_by_brand: Counter[int] = Counter()
        self._brand_cache: dict[int, tuple[list[int], list[recommend.RecItem]]] = {}

        outer = QVBoxLayout(self)
        outer.setContentsMargins(10, 4, 10, 10)
        outer.setSpacing(0)

        self.canvas = FloatingCanvas(owner)
        outer.addWidget(self.canvas, 1)

        root = QVBoxLayout(self.canvas)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)

        # Top sub-navigation bar (matches LibraryPage's 54px editorial header bar)
        self.top_bar = QWidget()
        self.top_bar.setObjectName("brandsTopBar")
        self.top_bar.setFixedHeight(54)
        bar = QHBoxLayout(self.top_bar)
        bar.setContentsMargins(18, 8, 18, 8)
        bar.setSpacing(8)
        self.view_title = QLabel("全部厂商")
        self.view_title.setObjectName("brandsViewTitle")
        self.view_title.setFont(font("editorial", 17, True))
        bar.addWidget(self.view_title)
        bar.addSpacing(4)
        self.tab_brands = _TabPill(
            owner, "全部厂商", lambda: self.set_tab("brands"), "brandsTabAll"
        )
        self.tab_radar = _TabPill(
            owner, "新作动态", lambda: self.set_tab("radar"), "brandsTabRadar"
        )
        self.tab_wishlist = _TabPill(
            owner, "站外想玩", lambda: self.set_tab("wishlist"), "brandsTabWishlist"
        )
        self.tab_brands.setChecked(True)
        bar.addWidget(self.tab_brands)
        bar.addWidget(self.tab_radar)
        bar.addWidget(self.tab_wishlist)
        bar.addStretch(1)
        self.sync_button = Button(owner, "同步推荐与新作…", self._open_sync)
        self.sync_button.setObjectName("brandsSyncBtn")
        self.sync_button.setFixedHeight(32)
        bar.addWidget(self.sync_button)
        root.addWidget(self.top_bar)

        self.bar_line = QWidget()
        self.bar_line.setFixedHeight(1)
        root.addWidget(self.bar_line)

        self.stack = QStackedWidget()
        root.addWidget(self.stack, 1)

        self._build_all_brands_view()
        self._build_radar_view()
        self._build_wishlist_view()
        self.apply_theme()

    def _build_all_brands_view(self) -> None:
        page = QWidget()
        lay = QHBoxLayout(page)
        lay.setContentsMargins(12, 12, 0, 12)
        lay.setSpacing(10)

        # Left rail (same floating SidebarWidget as LibraryPage)
        self.left_rail = SidebarWidget(self.owner)
        self.left_rail.setFixedWidth(260)
        rl = QVBoxLayout(self.left_rail)
        rl.setContentsMargins(14, 14, 14, 14)
        rl.setSpacing(10)

        self.brand_search = QLineEdit()
        self.brand_search.setObjectName("brandsSearch")
        self.brand_search.setPlaceholderText("搜厂商名或别名")
        self.brand_search.setClearButtonEnabled(True)
        self.brand_search.textChanged.connect(self._rebuild_brand_list)
        rl.addWidget(self.brand_search)

        flt_row = QHBoxLayout()
        flt_row.setSpacing(4)
        self.filter_pills: dict[str, _TabPill] = {}
        for key, label, obj in (
            ("all", "全部", "brandsFilterAll"),
            ("followed", "已关注", "brandsFilterFollowed"),
            ("new", "有新作", "brandsFilterNew"),
        ):
            btn = _TabPill(
                self.owner, label, lambda checked=False, k=key: self._set_brand_filter(k), obj, small=True
            )
            btn.setChecked(key == "all")
            self.filter_pills[key] = btn
            flt_row.addWidget(btn)
        flt_row.addStretch(1)
        rl.addLayout(flt_row)

        self.brand_list = QListWidget()
        self.brand_list.setObjectName("brandsList")
        self.brand_list.setFrameShape(QFrame.Shape.NoFrame)
        self.brand_list.currentItemChanged.connect(self._on_brand_list_changed)
        rl.addWidget(self.brand_list, 1)

        lay.addWidget(self.left_rail)

        # Right detail area
        self.brand_scroll = QScrollArea()
        self.brand_scroll.setFrameShape(QFrame.Shape.NoFrame)
        self.brand_scroll.setWidgetResizable(True)
        self.brand_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        surface = QWidget()
        surface.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        self.detail_box = QVBoxLayout(surface)
        self.detail_box.setContentsMargins(32, 24, 32, 32)
        self.detail_box.setSpacing(16)

        self.no_brand_label = QLabel("还没有已整理的厂商。可在作品「修改资料」或「整理品牌」里添加。")
        self.no_brand_label.setFont(font("body", 14))
        self.no_brand_label.setWordWrap(True)
        self.detail_box.addWidget(self.no_brand_label)

        self.detail_holder = QWidget()
        dh = QVBoxLayout(self.detail_holder)
        dh.setContentsMargins(0, 0, 0, 0)
        dh.setSpacing(16)

        # Header
        self.brand_title = QLabel()
        self.brand_title.setFont(font("title", 24, True))
        self.brand_title.setWordWrap(True)
        dh.addWidget(self.brand_title)

        self.brand_aliases = QLabel()
        self.brand_aliases.setFont(font("body", 12))
        self.brand_aliases.setWordWrap(True)
        dh.addWidget(self.brand_aliases)

        self.brand_links_label = QLabel()
        self.brand_links_label.setFont(font("mono", 11))
        self.brand_links_label.setWordWrap(True)
        dh.addWidget(self.brand_links_label)

        actions = QHBoxLayout()
        actions.setSpacing(8)
        self.follow_btn = Button(self.owner, "☆ 关注厂商", self._toggle_selected_follow)
        self.follow_btn.setObjectName("brandFollowBtn")
        self.filter_lib_btn = Button(self.owner, "在游戏库筛选", self._filter_in_library)
        self.filter_lib_btn.setObjectName("brandFilterLibraryBtn")
        self.sync_brand_btn = Button(self.owner, "同步该厂商", self._sync_selected_brand)
        self.sync_brand_btn.setObjectName("brandSyncBtn")
        self.mark_seen_btn = Button(self.owner, "标为已读", self._mark_selected_seen)
        self.mark_seen_btn.setObjectName("brandMarkSeenBtn")
        for b in (self.follow_btn, self.filter_lib_btn, self.sync_brand_btn, self.mark_seen_btn):
            b.setFixedHeight(34)
            actions.addWidget(b)
        actions.addStretch(1)
        dh.addLayout(actions)

        self.local_header = QLabel()
        self.local_header.setFont(font("body", 14, True))
        dh.addWidget(self.local_header)
        self.local_empty = QLabel("该厂商目前没有本地可见作品。")
        self.local_empty.setFont(font("body", 12))
        dh.addWidget(self.local_empty)
        self.local_grid = CardsGrid(spacing=12)
        dh.addWidget(self.local_grid)

        self.ext_header = QLabel()
        self.ext_header.setFont(font("body", 14, True))
        dh.addWidget(self.ext_header)
        self.ext_empty = QLabel()
        self.ext_empty.setFont(font("body", 12))
        self.ext_empty.setWordWrap(True)
        dh.addWidget(self.ext_empty)
        self.ext_grid = CardsGrid(spacing=12)
        dh.addWidget(self.ext_grid)
        dh.addStretch(1)

        self.detail_box.addWidget(self.detail_holder, 1)
        self.brand_scroll.setWidget(surface)
        lay.addWidget(self.brand_scroll, 1)
        self.stack.addWidget(page)

    def _build_radar_view(self) -> None:
        page = QWidget()
        lay = QVBoxLayout(page)
        lay.setContentsMargins(32, 20, 32, 24)
        lay.setSpacing(14)

        top = QHBoxLayout()
        top.setSpacing(10)
        self.radar_summary = QLabel("关注厂商的新作发现动态")
        self.radar_summary.setFont(font("body", 13))
        top.addWidget(self.radar_summary)
        top.addStretch(1)
        self.radar_sync_btn = Button(self.owner, "检查关注厂商新作", self._sync_radar, primary=True)
        self.radar_sync_btn.setObjectName("radarSyncBtn")
        self.radar_sync_btn.setFixedHeight(34)
        self.radar_mark_all_btn = Button(self.owner, "全部标为已读", self._mark_all_seen)
        self.radar_mark_all_btn.setObjectName("radarMarkAllSeenBtn")
        self.radar_mark_all_btn.setFixedHeight(34)
        top.addWidget(self.radar_sync_btn)
        top.addWidget(self.radar_mark_all_btn)
        lay.addLayout(top)

        scroll = QScrollArea()
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        scroll.setWidgetResizable(True)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        surface = QWidget()
        surface.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        sl = QVBoxLayout(surface)
        sl.setContentsMargins(0, 0, 0, 0)
        sl.setSpacing(12)

        self.radar_empty = QLabel()
        self.radar_empty.setFont(font("body", 13))
        self.radar_empty.setWordWrap(True)
        sl.addWidget(self.radar_empty)
        self.radar_goto_brands = Button(self.owner, "去全部厂商选择关注", lambda: self.set_tab("brands"))
        self.radar_goto_brands.setFixedHeight(34)
        sl.addWidget(self.radar_goto_brands, 0, Qt.AlignmentFlag.AlignLeft)
        self.radar_grid = CardsGrid(spacing=12)
        sl.addWidget(self.radar_grid)
        sl.addStretch(1)

        scroll.setWidget(surface)
        lay.addWidget(scroll, 1)
        self.stack.addWidget(page)

    def _build_wishlist_view(self) -> None:
        page = QWidget()
        lay = QVBoxLayout(page)
        lay.setContentsMargins(32, 20, 32, 24)
        lay.setSpacing(14)

        self.wishlist_summary = QLabel("在相似推荐或新作动态里点过「★ 想玩」的站外作品")
        self.wishlist_summary.setFont(font("body", 13))
        lay.addWidget(self.wishlist_summary)

        scroll = QScrollArea()
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        scroll.setWidgetResizable(True)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        surface = QWidget()
        surface.setSizePolicy(QSizePolicy.Policy.Ignored, QSizePolicy.Policy.Preferred)
        sl = QVBoxLayout(surface)
        sl.setContentsMargins(0, 0, 0, 0)
        sl.setSpacing(12)

        self.wishlist_empty = QLabel("还没有标记想玩的站外作品。浏览底部推荐或新作雷达时可以随手收藏。")
        self.wishlist_empty.setFont(font("body", 13))
        self.wishlist_empty.setWordWrap(True)
        sl.addWidget(self.wishlist_empty)
        self.wishlist_grid = CardsGrid(spacing=12)
        sl.addWidget(self.wishlist_grid)
        sl.addStretch(1)

        scroll.setWidget(surface)
        lay.addWidget(scroll, 1)
        self.stack.addWidget(page)

    def apply_theme(self) -> None:
        t = self.owner.theme
        self.view_title.setFont(font("editorial", 17, True))
        self.view_title.setStyleSheet(f"color:{t.roles['ink']}; background:transparent")
        self.bar_line.setStyleSheet(f"background:{t.roles['line']}")
        self.brand_aliases.setStyleSheet(f"color:{t.roles['sub']}; background:transparent")
        self.brand_links_label.setStyleSheet(f"color:{t.roles['faint']}; background:transparent")
        self.no_brand_label.setStyleSheet(f"color:{t.roles['sub']}; background:transparent")
        self.local_empty.setStyleSheet(f"color:{t.roles['sub']}; background:transparent")
        self.ext_empty.setStyleSheet(f"color:{t.roles['sub']}; background:transparent")
        self.radar_summary.setStyleSheet(f"color:{t.roles['sub']}; background:transparent")
        self.radar_empty.setStyleSheet(f"color:{t.roles['sub']}; background:transparent")
        self.wishlist_summary.setStyleSheet(f"color:{t.roles['sub']}; background:transparent")
        self.wishlist_empty.setStyleSheet(f"color:{t.roles['sub']}; background:transparent")
        self.brand_list.setStyleSheet(
            f"QListWidget {{ background:transparent; border:0; }} "
            f"QListWidget::item {{ padding:7px 8px; border-radius:8px; color:{t.roles['ink']}; }} "
            f"QListWidget::item:selected {{ background:{t.roles['usube']}; color:{t.roles['beni']}; }}"
        )
        for w in self.findChildren(QWidget):
            w.update()

    def set_tab(self, tab: str) -> None:
        if tab not in ("brands", "radar", "wishlist"):
            tab = "brands"
        self.active_tab = tab
        self.view_title.setText(self._TAB_TITLES[tab])
        self.tab_brands.setChecked(tab == "brands")
        self.tab_radar.setChecked(tab == "radar")
        self.tab_wishlist.setChecked(tab == "wishlist")
        self.stack.setCurrentIndex({"brands": 0, "radar": 1, "wishlist": 2}[tab])

    def _set_brand_filter(self, flt: str) -> None:
        self.brand_filter = flt
        for k, b in self.filter_pills.items():
            b.setChecked(k == flt)
        self._rebuild_brand_list()

    def select_brand(self, brand_id: int) -> None:
        page = self.owner.library_page
        if brand_id not in page.brands:
            return
        self.selected_brand_id = brand_id
        for i in range(self.brand_list.count()):
            item = self.brand_list.item(i)
            if item.data(Qt.ItemDataRole.UserRole) == brand_id:
                blocked = self.brand_list.blockSignals(True)
                self.brand_list.setCurrentRow(i)
                self.brand_list.blockSignals(blocked)
                break
        self._render_brand_detail()

    def unread_radar_count(self) -> int:
        return sum(1 for r in self._radar_items if r.is_new)

    def refresh(self) -> None:
        lp = self.owner.library_page
        snap = getattr(lp, "discover", None) or recommend.empty_snapshot()
        self._radar_items = recommend.list_radar_items(
            snap, lp.brands, lp.tags, lp.links, lp.works, lp.infos
        )
        self._wishlist_items = recommend.list_wishlist_items(
            snap, lp.brands, lp.tags, lp.links, lp.works, lp.infos, lp.metas
        )

        rec_index = getattr(lp, "rec_index", None)
        if rec_index is not None:
            self._brand_cache = recommend.brand_overview(rec_index)
            self._unread_by_brand = Counter()
            for bid, (_local_ids, ext_items) in self._brand_cache.items():
                unread = sum(1 for r in ext_items if r.is_new)
                if unread:
                    self._unread_by_brand[bid] = unread
        else:
            self._brand_cache = {}
            self._unread_by_brand = Counter()
            for bid in lp.brands:
                local_ids, ext_items = recommend.works_for_brand(
                    bid, lp.works, lp.metas, lp.brands, lp.tags, lp.infos, lp.links, snap
                )
                self._brand_cache[bid] = (local_ids, ext_items)
                unread = sum(1 for r in ext_items if r.is_new)
                if unread:
                    self._unread_by_brand[bid] = unread

        unread_total = self.unread_radar_count()
        self.tab_radar.setText(f"新作动态 ({unread_total})" if unread_total else "新作动态")
        self.tab_wishlist.setText(
            f"站外想玩 ({len(self._wishlist_items)})" if self._wishlist_items else "站外想玩"
        )
        if hasattr(self.owner, "header") and hasattr(self.owner.header, "set_brands_dot"):
            self.owner.header.set_brands_dot(unread_total > 0)

        writable = lp.writable()
        self.sync_button.setEnabled(bool(self.owner.lib))
        self.radar_sync_btn.setEnabled(writable and bool(snap.follows))

        self._rebuild_brand_list()
        self._render_radar()
        self._render_wishlist()

    def _rebuild_brand_list(self) -> None:
        lp = self.owner.library_page
        snap = getattr(lp, "discover", None) or recommend.empty_snapshot()
        q = meta.name_key(self.brand_search.text())

        rows = []
        for bid, b in lp.brands.items():
            if q and not any(q in meta.name_key(n) for n in (b.name, *b.aliases)):
                continue
            if self.brand_filter == "followed" and bid not in snap.follows:
                continue
            if self.brand_filter == "new" and self._unread_by_brand.get(bid, 0) == 0:
                continue
            local_ids, ext_items = self._brand_cache.get(bid, ([], []))
            rows.append((b, len(local_ids), len(ext_items)))

        rows.sort(
            key=lambda tup: (
                0 if tup[0].id in snap.follows else 1,
                -self._unread_by_brand.get(tup[0].id, 0),
                -tup[1],
                -tup[2],
                meta.name_key(tup[0].name),
            )
        )

        blocked = self.brand_list.blockSignals(True)
        self.brand_list.clear()
        chosen_row = -1
        for idx, (b, n_local, n_ext) in enumerate(rows):
            star = "★ " if b.id in snap.follows else ""
            unread = self._unread_by_brand.get(b.id, 0)
            parts = [f"{n_local} 本地"]
            if n_ext:
                parts.append(f"{n_ext} 站外")
            if unread:
                parts.append(f"+{unread} 新")
            item = QListWidgetItem(f"{star}{b.name}  ({ ' · '.join(parts) })")
            item.setData(Qt.ItemDataRole.UserRole, b.id)
            item.setToolTip(b.name + (f"\n别名：{'、'.join(b.aliases)}" if b.aliases else ""))
            self.brand_list.addItem(item)
            if b.id == self.selected_brand_id:
                chosen_row = idx

        if chosen_row < 0 and rows:
            chosen_row = 0
            self.selected_brand_id = rows[0][0].id
        elif not rows:
            if self.selected_brand_id not in lp.brands:
                self.selected_brand_id = None
        if chosen_row >= 0:
            self.brand_list.setCurrentRow(chosen_row)
        self.brand_list.blockSignals(blocked)
        self._render_brand_detail()

    def _on_brand_list_changed(self, current, previous) -> None:
        if current is None:
            return
        bid = current.data(Qt.ItemDataRole.UserRole)
        if bid != self.selected_brand_id:
            self.selected_brand_id = bid
            self._render_brand_detail()

    def _render_brand_detail(self) -> None:
        lp = self.owner.library_page
        snap = getattr(lp, "discover", None) or recommend.empty_snapshot()
        _clear_cards_grid(self.local_grid.flow)
        _clear_cards_grid(self.ext_grid.flow)

        bid = self.selected_brand_id
        if bid is None or bid not in lp.brands:
            self.no_brand_label.show()
            self.detail_holder.hide()
            return

        self.no_brand_label.hide()
        self.detail_holder.show()
        b = lp.brands[bid]
        self.brand_title.setText(b.name)
        if b.aliases:
            self.brand_aliases.setText("别名：" + "、".join(b.aliases))
            self.brand_aliases.show()
        else:
            self.brand_aliases.hide()

        blinks = snap.brand_links.get(bid) or []
        if blinks:
            self.brand_links_label.setText(
                "站点标识：" + " · ".join(f"{records.SITE_LABEL.get(s, s)} {sid}" for s, sid in blinks)
            )
            self.brand_links_label.show()
        else:
            self.brand_links_label.hide()

        followed = bid in snap.follows
        writable = lp.writable()
        self.follow_btn.setText("★ 已关注" if followed else "☆ 关注厂商")
        self.follow_btn.selected = followed
        self.follow_btn.choice = followed
        self.follow_btn.setEnabled(writable)
        self.follow_btn.update()

        self.filter_lib_btn.setEnabled(True)
        self.sync_brand_btn.setEnabled(writable)
        unread = self._unread_by_brand.get(bid, 0)
        self.mark_seen_btn.setVisible(unread > 0 and writable)

        local_ids, ext_items = self._brand_cache.get(bid, ([], []))
        self.local_header.setText(f"本地已入库 ({len(local_ids)})")
        thumb_cache = getattr(self.owner, "thumb_cache", None)

        if local_ids:
            self.local_empty.hide()
            self.local_grid.show()
            works_by_id = {x.id: x for x in lp.works}
            for wid in local_ids:
                w = works_by_id.get(wid)
                if w is None:
                    continue
                info = lp.infos.get(wid)
                work_links = lp.links.get(wid) or {}
                pref_site = next((s for s in records.SITE_ORDER if s in work_links), None)
                rec = recommend.RecItem(
                    in_library=True,
                    work_id=wid,
                    site=pref_site,
                    site_id=work_links.get(pref_site) if pref_site else None,
                    url=records.site_url(pref_site, work_links[pref_site]) if pref_site else "",
                    title=w.title,
                    translated_title=None,
                    brand_names=(b.name,),
                    brand_ids=(bid,),
                    release_date=info.release_date if info else None,
                    score=1.0,
                    reasons=("在库",),
                    same_brand=True,
                    thumb_path=None,
                    summary=info.summary if info else None,
                    tags=(),
                    feedback=None,
                    is_new=False,
                )
                card = RecCard(self.owner, rec, lp.cache, thumb_cache, self.local_grid)
                card.activated.connect(self._on_card_activated)
                self.local_grid.flow.addWidget(card)
                card.show()
        else:
            self.local_grid.hide()
            self.local_empty.show()

        self.ext_header.setText(f"同厂商其他作品（站外缓存 · {len(ext_items)}）")
        if ext_items:
            self.ext_empty.hide()
            self.ext_grid.show()
            for rec in ext_items:
                card = RecCard(self.owner, rec, lp.cache, thumb_cache, self.ext_grid)
                card.activated.connect(self._on_card_activated)
                self.ext_grid.flow.addWidget(card)
                card.show()
        else:
            self.ext_grid.hide()
            if blinks:
                self.ext_empty.setText("尚未同步该厂商站外作品，开启代理后可点击上方「同步该厂商」获取。")
            else:
                self.ext_empty.setText("尚未关联站外厂商编号，绑定该厂商任意一部 VNDB / DLsite 作品后即可自动识别。")
            self.ext_empty.show()

        self.local_grid.updateGeometry()
        self.ext_grid.updateGeometry()

    def _render_radar(self) -> None:
        lp = self.owner.library_page
        snap = getattr(lp, "discover", None) or recommend.empty_snapshot()
        _clear_cards_grid(self.radar_grid.flow)
        thumb_cache = getattr(self.owner, "thumb_cache", None)

        unread = self.unread_radar_count()
        self.radar_summary.setText(
            f"已关注 {len(snap.follows)} 家厂商 · 发现 {len(self._radar_items)} 部站外作品"
            + (f"（{unread} 部新发现）" if unread else "")
        )
        self.radar_mark_all_btn.setEnabled(unread > 0 and lp.writable())

        if not snap.follows:
            self.radar_grid.hide()
            self.radar_empty.setText("还没有关注任何厂商。先在「全部厂商」里点亮几个关注吧。")
            self.radar_empty.show()
            self.radar_goto_brands.show()
            return
        self.radar_goto_brands.hide()
        if not self._radar_items:
            self.radar_grid.hide()
            self.radar_empty.setText("关注厂商暂无站外新作缓存，开启代理后可点击「检查关注厂商新作」同步。")
            self.radar_empty.show()
            return

        self.radar_empty.hide()
        self.radar_grid.show()
        for rec in self._radar_items:
            card = RecCard(self.owner, rec, lp.cache, thumb_cache, self.radar_grid)
            card.activated.connect(self._on_card_activated)
            self.radar_grid.flow.addWidget(card)
            card.show()
        self.radar_grid.updateGeometry()

    def _render_wishlist(self) -> None:
        lp = self.owner.library_page
        _clear_cards_grid(self.wishlist_grid.flow)
        thumb_cache = getattr(self.owner, "thumb_cache", None)
        self.wishlist_summary.setText(f"共 {len(self._wishlist_items)} 部想玩作品")
        if not self._wishlist_items:
            self.wishlist_grid.hide()
            self.wishlist_empty.show()
            return
        self.wishlist_empty.hide()
        self.wishlist_grid.show()
        for rec in self._wishlist_items:
            card = RecCard(self.owner, rec, lp.cache, thumb_cache, self.wishlist_grid)
            card.activated.connect(self._on_card_activated)
            self.wishlist_grid.flow.addWidget(card)
            card.show()
        self.wishlist_grid.updateGeometry()

    def _on_card_activated(self, item: recommend.RecItem) -> None:
        if item.in_library and item.work_id is not None:
            self.owner.show_library()
            self.owner.library_page.open_detail(item.work_id)
            return
        if hasattr(self.owner, "open_external_work"):
            self.owner.open_external_work(item)

    def _toggle_selected_follow(self) -> None:
        if self.selected_brand_id is not None and hasattr(self.owner, "toggle_brand_follow"):
            self.owner.toggle_brand_follow(self.selected_brand_id)

    def _filter_in_library(self) -> None:
        if self.selected_brand_id is None:
            return
        lp = self.owner.library_page
        lp.focus_meta("brand", self.selected_brand_id)
        self.owner.show_library()

    def _sync_selected_brand(self) -> None:
        if self.selected_brand_id is not None and hasattr(self.owner, "sync_brand_discover"):
            self.owner.sync_brand_discover(self.selected_brand_id)

    def _mark_selected_seen(self) -> None:
        if self.selected_brand_id is not None and hasattr(self.owner, "mark_brands_seen"):
            self.owner.mark_brands_seen(self.selected_brand_id)

    def _mark_all_seen(self) -> None:
        if hasattr(self.owner, "mark_brands_seen"):
            self.owner.mark_brands_seen(None)

    def _sync_radar(self) -> None:
        if hasattr(self.owner, "sync_radar_discover"):
            self.owner.sync_radar_discover()

    def _open_sync(self) -> None:
        if hasattr(self.owner, "open_discover_sync"):
            self.owner.open_discover_sync()
