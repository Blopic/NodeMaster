from nodemaster.store import filter_region_rows, parse_region_latency_limits
from nodemaster.nodes import parse_one
from nodemaster.store import Store
from tests.test_release_023 import save_cdn_result


def test_region_latency_rules_normalize_fullwidth_punctuation_and_uk_alias():
    assert parse_region_latency_limits(" HK：100， uk : 330; KR:160 ") == {
        "HK": 100.0,
        "GB": 330.0,
        "KR": 160.0,
    }


def test_region_filter_does_not_turn_unlisted_countries_into_a_whitelist():
    rows = [
        {"id": 1, "protocol": "cdn", "location": {"country": "KR"}, "status": "passed", "latency": 180},
        {"id": 2, "protocol": "cdn", "location": {"country": "JP"}, "status": "passed", "latency": 150},
    ]
    selected = filter_region_rows(rows, {"region_latency_limits": "JP:160"})
    assert [row["id"] for row in selected] == [1, 2]


def test_region_filter_diagnostics_explain_empty_region_result():
    rows = [
        {"id": 1, "protocol": "cdn", "location": {"country": "KR"}, "status": "passed", "latency": 185},
        {"id": 2, "protocol": "cdn", "location": {"country": "KR"}, "status": "failed", "latency": 120},
    ]
    selected = filter_region_rows(rows, {"region_latency_limits": "KR:160"})
    assert selected == []


def test_store_list_nodes_returns_empty_filter_diagnostics(tmp_path):
    store = Store(tmp_path)
    store.initialize()
    ident = store.import_nodes([parse_one("192.0.2.1", "cdn")])["ids"][0]
    save_cdn_result(store, ident, 185, "ICN")
    result = store.list_nodes({"workspace": "cdn", "region_latency_limits": "KR:160"})
    assert result["items"] == []
    assert result["filter_diagnostics"]["regions"][0]["code"] == "KR"
    assert result["filter_diagnostics"]["regions"][0]["min_latency"] == 185
    assert result["filter_diagnostics"]["regions"][0]["reasons"] == {"over_limit": 1}
