import json
from pathlib import Path

from nodemaster.nodes import is_placeholder_host, parse_one, parse_payload
from nodemaster.network_info import COUNTRY_NAMES, EDGE_CITIES
from nodemaster.store import Store


def save_cdn_result(store: Store, node_id: int, latency: float, colo: str) -> None:
    task_id = store.create_task("detect", {})
    store.save_result(node_id, task_id, {
        "scope": "cdn",
        "level": "http",
        "status": "passed",
        "latency": latency,
        "speed": 10,
        "success_rate": 100,
        "jitter": 1,
        "score": 90,
        "data": {"samples": [{"resolved_ip": "192.0.2.10", "success": True, "cdn_colo": colo}]},
    })
    store.finish_task(task_id, "completed", {})


def test_common_edge_codes_include_country_and_chinese_city():
    assert EDGE_CITIES["LAS"] == ("US", "拉斯维加斯")
    assert EDGE_CITIES["PHX"] == ("US", "凤凰城")
    assert EDGE_CITIES["HAM"] == ("DE", "汉堡")
    assert EDGE_CITIES["FCO"] == ("IT", "罗马")
    assert COUNTRY_NAMES["US"] == "美国"
    assert COUNTRY_NAMES["DE"] == "德国"


def test_legacy_edge_results_are_backfilled_before_region_filtering(tmp_path):
    store = Store(tmp_path)
    store.initialize()
    nodes, errors = parse_payload("192.0.2.11\n192.0.2.12\n192.0.2.13", "txt", "cdn")
    assert errors == []
    ids = store.import_nodes(nodes)["ids"]
    save_cdn_result(store, ids[0], 508.2, "LAS")
    save_cdn_result(store, ids[1], 529.4, "HAM")
    save_cdn_result(store, ids[2], 240, "LAS")

    with store.connect(write=True) as db:
        db.execute("UPDATE results SET edge_location=NULL")
    store.initialize()

    rows = store.list_nodes({"workspace": "cdn", "region_latency_limits": "US:280, DE:330"}, -1)["items"]
    assert [row["host"] for row in rows] == ["192.0.2.13"]
    assert rows[0]["location"] == {
        "country": "US", "region": None,
        "city": "拉斯维加斯", "provider": "cloudflare", "colo": "LAS",
    }
    assert store.node_regions("cdn") == [{"country": "DE", "count": 1}, {"country": "US", "count": 2}]


def test_unknown_edge_can_fall_back_to_local_database_location(tmp_path):
    store = Store(tmp_path)
    store.initialize()
    node = parse_one("192.0.2.20", "cdn")
    node_id = store.import_nodes([node])["ids"][0]
    save_cdn_result(store, node_id, 200, "ZZZ")
    with store.connect(write=True) as db:
        db.execute("UPDATE results SET edge_location=json(?)", (json.dumps({
            "country": None, "region": None, "city": None,
            "provider": "cloudflare", "colo": "ZZZ",
        }),))
    store.save_quality("192.0.2.10", "dbip", "passed", {"country": "US", "city": "Phoenix"}, {})
    row = store.list_nodes({"workspace": "cdn"})["items"][0]
    assert row["location"]["country"] == "US"
    assert row["location"]["provider"] == "dbip"


def test_updated_timestamp_domains_are_filtered_from_direct_lists():
    assert is_placeholder_host("ipv4.list.updated.at")
    assert is_placeholder_host("ipv6.list.updated.at")
    rows, errors = parse_payload(
        "ipv4.list.updated.at:443#Upd20261130_13:34\n192.0.2.30:443#正常节点\n",
        "auto", "cdn",
    )
    assert errors == []
    assert [(row.host, row.name) for row in rows] == [("192.0.2.30", "正常节点")]


def test_nodes_filter_ui_keeps_stable_focus_and_menu_layout():
    root = Path(__file__).parents[1]
    nodes_view = (root / "frontend" / "src" / "views" / "NodesView.vue").read_text(encoding="utf-8")
    choices = (root / "frontend" / "src" / "components" / "FilterChoices.vue").read_text(encoding="utf-8")
    style = (root / "frontend" / "src" / "style.css").read_text(encoding="utf-8")
    assert "advancedFilterCount" in nodes_view
    assert ":disabled=\"!selected.length\"" in choices
    assert ".search-field:focus-within" in style
    assert ".search-field input:focus-visible" in style
    assert "font-variant-numeric: tabular-nums" in style
    assert ".region-latency-field { grid-column: 1 / -1; }" in style
