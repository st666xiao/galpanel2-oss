"""Tests for T1: Ren'Py static script parser and RouteFetchDialog Ren'Py entry."""
from __future__ import annotations

import textwrap
import time
import uuid
from pathlib import Path

import pytest
import shiboken6
from PySide6.QtWidgets import QWidget

from galpanel2.core import route_renpy, routes, store
from galpanel2.ui import route_widgets as RW
from galpanel2.ui.theme import NIGHT
from test_routes_ui import FakeCanvasAdapter, spin
from test_ui import app  # noqa: F401


def test_renpy_menu_conditions_fallthrough_and_dropped_option():
    src = textwrap.dedent(
        """\
        label start:
            "intro"
            menu:
                "Route A" if flag_a:
                    call helper
                    jump end_true
                "Route B":
                    pass
                "Dynamic":
                    jump expression next_lbl
            jump after_menu

        label helper:
            return

        label after_menu:
            menu:
                "Dead End Option":
                    pass
                "To Normal":
                    jump end_normal

        label end_true:
            return

        label end_normal:
            return
        """
    )
    graph, notes = route_renpy.parse_renpy_sources({"script.rpy": src})
    routes.validate_route_graph(graph)
    nb = {n.id: n for n in graph.nodes}

    assert nb["lbl_start"].kind == "start"
    assert nb["menu_start_1"].kind == "choice"
    assert nb["menu_start_1"].title.startswith("选择：Route A / Route B / Dynamic")

    outs1 = {e.label: e for e in graph.edges if e.source == "menu_start_1"}
    assert outs1["Route A"].condition == "flag_a"
    assert outs1["Route A"].target == "lbl_helper"  # first jump/call in option block
    assert outs1["Route B"].target == "lbl_after_menu"  # falls through to jump after menu
    assert outs1["Dynamic"].target == "lbl_after_menu"  # dynamic jump ignored -> falls back to post-menu jump

    outs2 = {e.label: e for e in graph.edges if e.source == "menu_after_menu_1"}
    assert outs2["Dead End Option"].target == "lbl_end_true"  # no post-menu jump -> falls back to next label in file
    assert outs2["To Normal"].target == "lbl_end_normal"
    assert any("动态跳转" in n for n in notes)


def test_renpy_dropped_option_at_eof_and_missing_target():
    src = textwrap.dedent(
        """\
        label start:
            jump missing_lbl
            menu:
                "Keep":
                    jump end_ok
                "DropMe":
                    pass

        label end_ok:
            return
        """
    )
    # Put menu in last label so there is no post-menu jump and no next label in file.
    src2 = textwrap.dedent(
        """\
        label start:
            jump missing_lbl
            jump last_lbl

        label last_lbl:
            menu:
                "Keep":
                    jump end_ok
                "DropMe":
                    pass

        label end_ok:
            return
        """
    )
    graph, notes = route_renpy.parse_renpy_sources({"a.rpy": src2})
    routes.validate_route_graph(graph)
    assert any("missing_lbl" in n for n in notes)

    src3 = textwrap.dedent(
        """\
        label start:
            menu:
                "To A":
                    jump end_a
                "Nowhere":
                    pass
        label end_a:
            return
        label tail:
            menu:
                "NowhereAtEof":
                    pass
                "BackA":
                    jump end_a
        """
    )
    src4 = textwrap.dedent(
        """\
        label start:
            jump tail
        label end_a:
            return
        label tail:
            menu:
                "NowhereAtEof":
                    pass
                "BackA":
                    jump end_a
        """
    )
    g4, n4 = route_renpy.parse_renpy_sources({"b.rpy": src4})
    routes.validate_route_graph(g4)
    outs = {e.label: e for e in g4.edges if e.source == "menu_tail_1"}
    assert set(outs) == {"BackA"}
    assert any("没有跳转目标的菜单选项" in n for n in n4)


def test_renpy_local_labels_fallthrough_collapse_and_determinism():
    src = textwrap.dedent(
        """\
        label start:
            jump ch1

        label ch1:
            "line 1"

        label ch2(arg=1):
            menu:
                "Local":
                    jump .sub
                "Bad":
                    jump bad_end

        label .sub:
            "sub"
            jump good_end

        label good_end:
            return

        label bad_end:
            return
        """
    )
    g1, _ = route_renpy.parse_renpy_sources({"b.rpy": src, "a.rpy": "# comment\n"})
    g2, _ = route_renpy.parse_renpy_sources({"a.rpy": "# comment\n", "b.rpy": src})
    assert routes.graph_to_dict(g1) == routes.graph_to_dict(g2)

    nb = {n.id: n for n in g1.nodes}
    assert "lbl_ch1" not in nb
    assert "lbl_ch2" not in nb
    assert "lbl_ch2_sub" in nb and nb["lbl_ch2_sub"].title == "ch2.sub"
    assert any(e.source == "lbl_start" and e.target == "menu_ch2_1" and e.kind == "auto" for e in g1.edges)


def test_renpy_cycle_removal_and_ending_types():
    src = textwrap.dedent(
        """\
        label start:
            menu:
                "T":
                    jump route_true
                "G":
                    jump route_good
                "B":
                    jump route_bad
                "N":
                    jump route_normal
                "H":
                    jump route_harem
                "Loop":
                    jump looper

        label looper:
            jump start

        label route_true:
            return
        label route_good:
            return
        label route_bad:
            return
        label route_normal:
            return
        label route_harem:
            return
        label unused_dead:
            return
        """
    )
    graph, notes = route_renpy.parse_renpy_sources({"s.rpy": src})
    routes.validate_route_graph(graph)
    nb = {n.id: n for n in graph.nodes}
    assert "lbl_unused_dead" not in nb
    assert not any(e.target == "lbl_start" for e in graph.edges)
    assert any("去掉了 1 条回跳边" in n for n in notes)
    assert nb["lbl_route_true"].ending_type == "true"
    assert nb["lbl_route_good"].ending_type == "good"
    assert nb["lbl_route_bad"].ending_type == "bad"
    assert nb["lbl_route_normal"].ending_type == "normal"
    assert nb["lbl_route_harem"].ending_type == "harem"
    assert nb["lbl_looper"].kind == "ending" and nb["lbl_looper"].ending_type == "other"


def test_renpy_long_and_colliding_ids_and_comments():
    long_lbl = "very_long_" + ("x" * 70)
    src = textwrap.dedent(
        f"""\
        label start: # inline comment
            "text with # hash"
            menu:
                "Long":
                    jump {long_lbl}
                "Dot":
                    jump a.b
                "Under":
                    jump a_b

        label {long_lbl}:
            return

        label a.b:
            return

        label a_b:
            return
        """
    )
    graph, _ = route_renpy.parse_renpy_sources({"c.rpy": src})
    routes.validate_route_graph(graph)
    titles = {n.title: n.id for n in graph.nodes}
    assert len(titles[long_lbl]) <= 64
    assert titles["a.b"] != titles["a_b"]
    assert len(titles["a.b"]) <= 64 and len(titles["a_b"]) <= 64


def test_renpy_dir_skips_tl_renpy_and_errors(tmp_path):
    g1 = tmp_path / "g1" / "game"
    (g1 / "tl" / "chinese").mkdir(parents=True)
    (g1 / "renpy" / "common").mkdir(parents=True)
    (g1 / "script.rpy").write_text("label start:\n    jump fin\nlabel fin:\n    return\n", encoding="utf-8-sig")
    (g1 / "tl" / "chinese" / "tr.rpy").write_text("label start:\n    jump bad_tl\nlabel bad_tl:\n    return\n", encoding="utf-8")
    (g1 / "renpy" / "common" / "sys.rpy").write_text("label bad_sys:\n    return\n", encoding="utf-8")

    graph, _ = route_renpy.parse_renpy_dir(str(g1))
    ids = {n.id for n in graph.nodes}
    assert "lbl_bad_tl" not in ids and "lbl_bad_sys" not in ids

    g2 = tmp_path / "g2" / "game"
    g2.mkdir(parents=True)
    (g2 / "script.rpyc").write_bytes(b"RENPY RPC2")
    with pytest.raises(routes.RouteError, match=r"rpyc|rpa"):
        route_renpy.parse_renpy_dir(str(g2))

    g3 = tmp_path / "g3" / "game"
    g3.mkdir(parents=True)
    with pytest.raises(routes.RouteError, match="没有找到 .rpy"):
        route_renpy.parse_renpy_dir(str(g3))

    with pytest.raises(routes.RouteError, match="没有找到 label start"):
        route_renpy.parse_renpy_sources({"x.rpy": "label intro:\n    return\n"})

    g4 = tmp_path / "g4" / "game"
    g4.mkdir(parents=True)
    for i in range(5):
        (g4 / f"s{i}.rpy").write_text("label start:\n    return\n" if i == 0 else f"label x{i}:\n    return\n", encoding="utf-8")
    with pytest.raises(routes.RouteError, match="文件数"):
        route_renpy.parse_renpy_dir(str(g4), max_files=3)
    with pytest.raises(routes.RouteError, match="总大小"):
        route_renpy.parse_renpy_dir(str(g4), max_bytes=20)

    big = "label start:\n    menu:\n" + "".join(f'        "c{i}":\n            jump e{i}\n' for i in range(350)) + \
          "".join(f"label e{i}:\n    return\n" for i in range(350))
    with pytest.raises(routes.RouteError, match="超过 300"):
        route_renpy.parse_renpy_sources({"big.rpy": big})


def test_renpy_ui_dialog_button_and_save(app, tmp_path):
    game_root = tmp_path / "RenpyGame"
    (game_root / "game").mkdir(parents=True)
    (game_root / "game" / "script.rpy").write_text(
        "label start:\n    menu:\n        \"Go\":\n            jump fin_good\nlabel fin_good:\n    return\n",
        encoding="utf-8",
    )
    plain_root = tmp_path / "PlainGame"
    plain_root.mkdir(parents=True)

    db_path = tmp_path / "renpy_ui.galdb"
    with store.create_library(str(db_path)) as lib:
        with lib.transaction() as c:
            c.execute(
                "INSERT INTO works(id,uuid,title,added_at,updated_at) VALUES(1,?,?,?,?)",
                (str(uuid.uuid4()), "RenPyWork", "2026-01-01", "2026-01-01"),
            )
            c.execute(
                "INSERT INTO copies(id,work_id,kind,path,path_key,availability,origin,added_at) "
                "VALUES(10,1,'folder',?,?, 'ok','scan','2026-01-01')",
                (str(game_root), str(game_root).casefold()),
            )
            c.execute(
                "INSERT INTO works(id,uuid,title,added_at,updated_at) VALUES(2,?,?,?,?)",
                (str(uuid.uuid4()), "PlainWork", "2026-01-01", "2026-01-01"),
            )
            c.execute(
                "INSERT INTO copies(id,work_id,kind,path,path_key,availability,origin,added_at) "
                "VALUES(20,2,'folder',?,?, 'ok','scan','2026-01-01')",
                (str(plain_root), str(plain_root).casefold()),
            )

        owner = QWidget()
        owner.lib = lib
        owner.theme = NIGHT

        dlg_plain = RW.RouteFetchDialog(owner, 2, canvas_factory=FakeCanvasAdapter)
        dlg_plain.show()
        spin(app, lambda: bool(dlg_plain.titles) and "未找到 game" in dlg_plain.renpy_button.toolTip())
        assert not dlg_plain.renpy_button.isEnabled()
        dlg_plain.close()
        spin(app, lambda: not RW._RUNNING)

        saved: list[routes.WorkRoute] = []
        dlg = RW.RouteFetchDialog(owner, 1, canvas_factory=FakeCanvasAdapter, on_saved=saved.append)
        dlg.show()
        spin(app, lambda: dlg.renpy_button.isEnabled())

        dlg.renpy_button.click()
        spin(app, lambda: dlg.save_button.isEnabled())
        assert "编译通过" in dlg.preview_summary.text()

        dlg.save_button.click()
        spin(app, lambda: not shiboken6.isValid(dlg) or dlg._closed)
        spin(app, lambda: not RW._RUNNING)
        assert len(saved) == 1
        rt = routes.get_route(lib, 1)
        assert rt is not None
        assert rt.source.kind == "file"
        assert rt.source.label == "Ren'Py 脚本：1 个文件"
        owner.close()
        app.processEvents()
