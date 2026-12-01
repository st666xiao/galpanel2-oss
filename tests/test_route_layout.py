"""Tests for pure-Python DAG layout engine and offline XSS-safe SVG HTML renderer."""
from __future__ import annotations

import pytest

from galpanel2.core import route_html, route_layout, routes
from galpanel2.ui.theme import DAY, MEDIA, NIGHT


def _complex_graph() -> routes.RouteGraph:
    return routes.validate_route_graph(
        {
            "schema_version": 1,
            "recommended_order": ["common", "a_route", "true_route"],
            "routes": [
                {"id": "common", "name": "共通线", "color_token": "sub"},
                {"id": "a_route", "name": "A线", "color_token": "wakaba"},
                {"id": "true_route", "name": "真结局线", "spoiler_name": "隐藏路线", "color_token": "kin", "is_spoiler": True},
            ],
            "nodes": [
                {"id": "s1", "kind": "start", "title": "序章"},
                {"id": "s2", "kind": "start", "title": "分支入口2"},
                {"id": "c1", "kind": "chapter", "title": "第1章", "route_id": "common"},
                {"id": "sv", "kind": "save", "title": "SAVE 1", "route_id": "common", "save_slot": "SAVE 1"},
                {"id": "a1", "kind": "choice", "title": "选A", "route_id": "a_route"},
                {"id": "a_end", "kind": "ending", "title": "A Good End", "route_id": "a_route", "ending_type": "good"},
                {
                    "id": "t_end",
                    "kind": "ending",
                    "title": "True End</script><img src=x onerror=alert(1)>",
                    "route_id": "true_route",
                    "ending_type": "true",
                    "spoiler": True,
                    "spoiler_title": "隐藏真结局",
                },
                {"id": "iso", "kind": "chapter", "title": "独立番外"},
            ],
            "edges": [
                {"id": "e1", "source": "s1", "target": "c1", "kind": "auto"},
                {"id": "e2", "source": "c1", "target": "sv", "kind": "auto"},
                {"id": "e3", "source": "sv", "target": "a1", "kind": "choice", "label": "选A"},
                {"id": "e4", "source": "a1", "target": "a_end", "kind": "choice", "label": "继续"},
                {"id": "e5", "source": "sv", "target": "t_end", "kind": "load_save", "label": "解锁分支", "spoiler": True},
                {"id": "e6", "source": "s2", "target": "a_end", "kind": "unlock", "label": "捷径"},
            ],
        }
    )


def _boxes_overlap(a: route_layout.LayoutNode, b: route_layout.LayoutNode) -> bool:
    return not (
        a.x + a.width <= b.x
        or b.x + b.width <= a.x
        or a.y + a.height <= b.y
        or b.y + b.height <= a.y
    )


@pytest.mark.parametrize("direction", ["LR", "TB"])
def test_layout_deterministic_and_non_overlapping(direction):
    graph = _complex_graph()
    lay1 = route_layout.compute_layout(graph, direction=direction)
    lay2 = route_layout.compute_layout(graph, direction=direction)
    assert lay1 == lay2
    assert set(lay1.nodes) == {n.id for n in graph.nodes}
    assert lay1.width >= 320 and lay1.height >= 180

    placed = list(lay1.nodes.values())
    for i, a in enumerate(placed):
        assert a.x >= 0 and a.y >= 0
        assert a.x + a.width <= lay1.width
        assert a.y + a.height <= lay1.height
        for b in placed[i + 1:]:
            assert not _boxes_overlap(a, b), f"{a.id} overlaps {b.id} in {direction}"

    for le in lay1.edges:
        assert len(le.points) >= 2
        if direction == "LR":
            assert lay1.nodes[le.source].x < lay1.nodes[le.target].x
        else:
            assert lay1.nodes[le.source].y < lay1.nodes[le.target].y


def test_layout_rejects_invalid_direction():
    with pytest.raises(ValueError):
        route_layout.compute_layout(_complex_graph(), direction="RL")


@pytest.mark.parametrize("theme", [MEDIA, DAY, NIGHT])
def test_route_html_is_offline_xss_safe_and_themed(theme):
    graph = _complex_graph()
    route = routes.WorkRoute(
        work_id=1,
        graph=graph,
        source=routes.RouteSource(kind="text", label="本地"),
        raw_text=None,
        spoiler_mode="hide",
        updated_at="2026-01-01T00:00:00Z",
        progress=frozenset({"a_end"}),
    )
    html = route_html.build_route_html(route, theme.roles, direction="LR", interactive_wheel=False)

    stripped_ns = html.replace("http://www.w3.org/2000/svg", "")
    assert "http://" not in stripped_ns and "https://" not in stripped_ns
    assert "innerHTML" not in html
    assert "</script><img" not in html
    assert "<\\/script><img" in html
    assert theme.roles["paper"] in html
    assert theme.roles["beni"] in html
    assert '"spoilerMode":"hide"' in html
    assert '"progress":["a_end"]' in html
