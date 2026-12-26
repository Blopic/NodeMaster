import asyncio
import json
from time import monotonic, sleep

import pytest
from fastapi.testclient import TestClient

from nodemaster.api import create_app
from nodemaster.quality import QualityService
from nodemaster.store import Store


def finish(client, task_id):
    deadline = monotonic() + 5
    while monotonic() < deadline:
        task = client.get(f"/api/tasks/{task_id}").raise_for_status().json()
        if task["state"] not in {"queued", "running"}:
            assert task["state"] == "completed", task
            return task
        sleep(0.01)
    pytest.fail("detection task did not finish")


def save_result(store, node_id, latency, score, *, level="http", mode=None, status="passed", error=None):
    task = store.create_task("detect", {})
    data = {"target": {"relay_mode": mode} if mode else {}, "samples": [{"error": error}]}
    store.save_result(node_id, task, {"scope": "fixture", "level": level, "status": status,
        "latency": latency, "score": score, "speed": 5, "success_rate": 100, "data": data})
    store.finish_task(task, "completed", {})


def test_cdn_quality_switch_leaves_turn_and_manual_quality_enabled(tmp_path, monkeypatch):
    calls = []

    async def query(self, ip, provider, key, settings):
        calls.append((ip, provider))
        self.store.save_quality(ip, provider, "passed", {"country": "US", "network_type": "hosting"}, {})
        return "passed", 1

    async def probe(node, settings, level):
        row = {"resolved_ip": node.host, "success": True}
        if node.host == "1.1.1.1":
            row["cdn_colo"] = "HKG"
        return {"scope": node.protocol, "level": "http" if node.protocol == "cdn" else level,
                "status": "passed", "latency": 20, "score": 90, "success_rate": 100, "data": {"samples": [row]}}

    monkeypatch.setattr(QualityService, "query", query)
    app = create_app(tmp_path, probe=probe)
    with TestClient(app) as client:
        assert client.get("/api/settings").json()["quality_cdn_third_party_enabled"] is False
        client.put("/api/settings", json={"quality_ipapi_enabled": True, "quality_ipwhois_enabled": True,
            "ipinfo_key": "test-key", "abuseipdb_key": "test-key"}).raise_for_status()
        cdn = client.post("/api/import", json={"kind": "cdn", "content": "1.1.1.1\n1.0.0.1"}).json()["ids"]
        client.post("/api/import", json={"content": "turn://8.8.8.8\nstun://9.9.9.9"}).raise_for_status()
        task = client.post("/api/tasks", json={"kind": "workflow", "group": "all",
            "subtasks": ["detect", "quality"]}).raise_for_status().json()
        finish(client, task["task_id"])
        assert {(ip, name) for ip, name in calls if ip in {"1.1.1.1", "1.0.0.1"}} == {("1.0.0.1", "dbip")}
        for ip in ("8.8.8.8", "9.9.9.9"):
            assert {name for address, name in calls if address == ip} == {"ipapi", "ipwhois", "dbip", "ipinfo", "abuseipdb"}
        assert client.get(f"/api/nodes/{cdn[0]}").json()["location"]["country"] == "HK"

        calls.clear()
        task = client.post("/api/tasks", json={"kind": "workflow", "group": "cdn",
            "subtasks": ["detect", "quality"]}).raise_for_status().json()
        finish(client, task["task_id"])
        assert calls == []
        client.post(f"/api/nodes/{cdn[0]}/ip-quality").raise_for_status()
        assert {name for _, name in calls} == {"ipapi", "ipwhois", "dbip", "ipinfo", "abuseipdb"}

        calls.clear()
        response = client.put("/api/settings", json={"quality_cdn_third_party_enabled": True,
            "quality_ipapi_enabled": True, "quality_ipwhois_enabled": True}).raise_for_status()
        assert response.json()["quality_cdn_third_party_enabled"] is True
        assert Store(tmp_path).get_setting("app")["quality_cdn_third_party_enabled"] is True
        task = client.post("/api/tasks", json={"kind": "quality", "group": "cdn",
            "only_expired": False}).raise_for_status().json()
        finish(client, task["task_id"])
        for ip in ("1.1.1.1", "1.0.0.1"):
            assert {name for address, name in calls if address == ip} == {"ipapi", "ipwhois", "dbip", "ipinfo", "abuseipdb"}


def test_cdn_region_latency_applies_before_rank_pagination_and_delivery(tmp_path):
    fixtures = [
        ("1.0.0.1", "HK", 100, 80, "passed"),
        ("1.0.0.2", "HK", 101, 99, "passed"),
        ("1.0.0.3", "HK", 90, 70, "passed"),
        ("1.0.0.4", "HK", None, 99, "passed"),
        ("1.0.0.5", "HK", 40, 99, "partial"),
        ("1.0.0.6", "US", 280, 95, "passed"),
        ("1.0.0.7", "US", 281, 90, "passed"),
        ("1.0.0.8", "AU", 150, 82, "passed"),
        ("1.0.0.9", "AU", 151, 90, "passed"),
        ("1.0.0.10", None, None, None, "untested"),
        ("1.0.0.11", "HK", None, None, "untested"),
    ]
    app = create_app(tmp_path)
    with TestClient(app) as client:
        store = app.state.store
        ids = client.post("/api/import", json={"kind": "cdn",
            "content": "\n".join(host for host, *_ in fixtures)}).raise_for_status().json()["ids"]
        for node_id, (host, country, latency, score, status) in zip(ids, fixtures, strict=True):
            if country:
                store.save_quality(host, "dbip", "passed", {"country": country}, {})
            if status != "untested":
                save_result(store, node_id, latency, score, status=status)

        rules = "hk : 100,US:280"
        filters = {"workspace": "cdn", "region_latency_limits": rules, "max_latency": 150,
                   "per_region_limit": 1, "sort": "latency", "ascending": True}
        first = client.get("/api/nodes", params=filters | {"limit": 2}).raise_for_status().json()
        second = client.get("/api/nodes", params=filters | {"limit": 2, "offset": 2}).raise_for_status().json()
        assert first["total"] == second["total"] == 3
        assert first["regions"] == [{"country": "AU", "count": 1}, {"country": "HK", "count": 1}, {"country": "US", "count": 1}]
        # B-06: per_region_limit respects explicit sort=latency ascending=True (1.0.0.3 @ 90ms beats 1.0.0.1 @ 100ms in HK).
        assert [row["host"] for row in first["items"] + second["items"]] == ["1.0.0.3", "1.0.0.8", "1.0.0.6"]
        export = client.post("/api/export", json={"format": "txt", "addresses_only": True,
            "filters": filters}).raise_for_status()
        assert export.text.splitlines() == ["1.0.0.3:443", "1.0.0.8:443", "1.0.0.6:443"]
        assert client.post("/api/nodes/retain", json={"filters": filters}).json()["kept"] == 3
        score_ranked = client.get("/api/nodes", params=filters | {"sort": "score", "ascending": False}).raise_for_status().json()
        assert [row["host"] for row in score_ranked["items"]] == ["1.0.0.6", "1.0.0.8", "1.0.0.1"]

        ranked = {key: filters[key] for key in ("region_latency_limits", "max_latency", "per_region_limit")}
        params = ranked | {"group": "cdn", "mode": "overall", "limit": 2}
        one = client.get("/api/suggestions", params=params).raise_for_status().json()
        two = client.get("/api/suggestions", params=params | {"offset": 2}).raise_for_status().json()
        assert one["total"] == two["total"] == 3
        assert [row["host"] for row in one["items"] + two["items"]] == ["1.0.0.6", "1.0.0.8", "1.0.0.1"]
        export = client.post("/api/export", json={"format": "txt", "addresses_only": True,
            "recommendation": {"group": "cdn", "mode": "overall", "all_matches": True, "filters": ranked}}).raise_for_status()
        assert export.text.splitlines() == ["1.0.0.6:443", "1.0.0.8:443", "1.0.0.1:443"]

        no_global = client.get("/api/nodes", params={"workspace": "cdn", "region_latency_limits": rules}).json()
        assert {row["host"] for row in no_global["items"]} == {
            "1.0.0.1", "1.0.0.3", "1.0.0.6", "1.0.0.8", "1.0.0.9", "1.0.0.10"}
        malformed = ("HK:100, hk:50", "HK:-1", "HK:nan", "HKG:100", "HK:1, foo")
        for rule in malformed:
            assert client.get("/api/nodes", params={"region_latency_limits": rule}).status_code == 422
        saved_nodes = client.put("/api/nodes/filter-preset?workspace=cdn",
            json={"filters": ranked}).raise_for_status().json()
        saved_suggestions = client.put("/api/suggestions/filter-preset?group=cdn",
            json={"mode": "overall", "filters": ranked}).raise_for_status().json()
        assert saved_nodes["filters"]["region_latency_limits"] == saved_suggestions["filters"]["region_latency_limits"] == rules
        assert json.loads((tmp_path / "node-filters.json").read_text())["cdn"] == saved_nodes["filters"]
    with TestClient(create_app(tmp_path)) as client:
        assert client.get("/api/nodes/filter-preset?workspace=cdn").json() == saved_nodes
        assert client.get("/api/suggestions/filter-preset?group=cdn").json() == saved_suggestions


def test_relay_filters_select_latest_result_per_mode_and_keep_legacy_udp(tmp_path):
    app = create_app(tmp_path)
    with TestClient(app) as client:
        store = app.state.store
        first, second = client.post("/api/import", json={"content": "turn://8.8.8.8\nturn://9.9.9.9"}).json()["ids"]
        save_result(store, first, 80, 90, level="full")
        save_result(store, first, None, None, level="full", mode="tcp", status="unsupported",
                    error="tcp_relay_unsupported")
        save_result(store, first, 20, 99, level="standard")
        save_result(store, second, 40, 95, level="full", mode="tcp")
        save_result(store, second, None, None, level="full", mode="stun", status="partial", error="stun_peer_timeout")
        detail = client.get(f"/api/nodes/{first}").raise_for_status().json()
        assert detail["relay_capabilities"]["udp"]["mode"] == "echo"
        assert detail["relay_capabilities"]["udp"]["status"] == "passed"
        assert detail["relay_capabilities"]["tcp"]["status"] == "unsupported"
        assert detail["relay_capabilities"]["tcp"]["error"] == "tcp_relay_unsupported"
        for mode, ids in (("udp", [first]), ("echo", [first]), ("stun", []), ("tcp", [second])):
            view = client.get("/api/nodes", params={"workspace": "turn", "relay_mode": mode,
                "status": "passed"}).raise_for_status().json()
            assert [node["id"] for node in view["items"]] == ids
            suggestions = client.get("/api/suggestions", params={"group": "turn", "relay_mode": mode,
                "region_latency_limits": "US:0"}).raise_for_status().json()
            assert [node["id"] for node in suggestions["items"]] == ids


async def test_udp_echo_timeout_diagnoses_tcp_listener_on_same_port():
    from nodemaster.config import Settings
    from nodemaster.probes import check_relay_target

    async def tcp_handler(reader, writer):
        writer.close()
        await writer.wait_closed()

    loop = asyncio.get_running_loop()
    server = None
    transport = None
    last_bind_error = None
    for _ in range(32):
        server = await asyncio.start_server(tcp_handler, "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        try:
            transport, _ = await loop.create_datagram_endpoint(
                asyncio.DatagramProtocol, local_addr=("127.0.0.1", port))
            break
        except OSError as exc:
            last_bind_error = exc
            server.close()
            await server.wait_closed()
            server = None

    if server is None or transport is None:
        pytest.skip(f"could not allocate matching TCP/UDP port: {last_bind_error}")

    try:
        result = await check_relay_target(Settings(relay_mode="echo", relay_host="127.0.0.1", relay_port=port, relay_echo_timeout=0.1))
        assert result == {"status": "echo_timeout", "tcp_reachable": True}
    finally:
        transport.close()
        server.close()
        await server.wait_closed()
