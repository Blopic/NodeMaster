import asyncio

import httpx
from fastapi.testclient import TestClient

import nodemaster.api as api_module
from nodemaster.api import create_app
from nodemaster.config import Settings
from nodemaster.jobs import TaskManager
from nodemaster.nodes import parse_one
from nodemaster.quality import QualityService
from nodemaster.sources import resolve_over_https
from nodemaster.store import Store


def test_task_api_accepts_top_level_node_ids_for_detect_and_quality(tmp_path, monkeypatch):
    enqueued = {}

    async def enqueue(_manager, kind, options):
        enqueued[kind] = options
        return len(enqueued)

    monkeypatch.setattr(api_module.TaskManager, "enqueue", enqueue)
    with TestClient(create_app(tmp_path)) as client:
        for kind in ("detect", "quality"):
            response = client.post("/api/tasks", json={
                "kind": kind, "ids": [12, 34], "filters": {"workspace": "turn"},
            })
            assert response.status_code == 200, response.text
            assert response.json()["task_id"] == len(enqueued)
    for options in enqueued.values():
        assert options["ids"] == [12, 34]
        assert options["filters"] == {"workspace": "turn"}


def test_ip_quality_usage_never_returns_provider_keys(tmp_path):
    secret = "fixture-provider-secret"
    with TestClient(create_app(tmp_path)) as client:
        assert client.put("/api/settings", json={"ipinfo_key": secret}).status_code == 200
        response = client.get("/api/ip-quality/usage")
        assert response.status_code == 200
        data = response.json()
        assert all(type(value) is bool for value in data["configured"].values())
        assert data["configured"]["ipinfo"] is True
        assert secret not in response.text


async def test_quality_service_honors_request_timeout_above_two_point_five_seconds(tmp_path):
    store = Store(tmp_path)
    store.initialize()
    store.set_settings({}, {"ipinfo_key": "fixture-key"})
    settings = Settings(request_timeout=3.5, quality_dbip_enabled=False, quality_location_fallback=False)

    async def handler(_request):
        await asyncio.sleep(2.7)
        return httpx.Response(200, json={"ip": "8.8.8.8", "country": "US"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        result = await QualityService(store, settings, client).check("8.8.8.8")
    assert result["status"] == "passed"
    assert result["providers"]["ipinfo"] == "passed"


async def test_quality_provider_cools_down_after_three_consecutive_timeouts(tmp_path):
    store = Store(tmp_path)
    store.initialize()
    store.set_settings({}, {"ipinfo_key": "fixture-key"})
    settings = Settings(request_timeout=0.05, quality_timeout=0.05, quality_dbip_enabled=False,
                        quality_location_fallback=False, quality_interval_seconds=1)

    async def handler(_request):
        await asyncio.sleep(0.15)
        return httpx.Response(200, json={"ip": "8.8.8.8", "country": "US"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        service = QualityService(store, settings, client)
        for ip in ("8.8.8.8", "1.1.1.1", "9.9.9.9"):
            service.next_request["ipinfo"] = 0
            result = await service.check(ip, force=True)
            assert result["providers"]["ipinfo"] == "timeout"
        service.next_request["ipinfo"] = 0
        cooled = await service.check("4.2.2.2", force=True)

    assert cooled["providers"]["ipinfo"] == "timeout_cooldown"
    assert cooled["calls"] == 0


async def test_resolve_over_https_keeps_ipv4_when_aaaa_times_out():
    async def handler(request):
        if request.url.params["type"] == "AAAA":
            raise httpx.ReadTimeout("simulated AAAA timeout", request=request)
        return httpx.Response(200, json={"Status": 0, "Answer": [
            {"name": "source.example.", "type": 1, "data": "185.199.108.133"},
        ]})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        assert await resolve_over_https(client, "source.example", 2) == ["185.199.108.133"]


def test_summary_counts_quality_address_for_domain_node(tmp_path):
    store = Store(tmp_path)
    store.initialize()
    node_id = store.import_nodes([parse_one("cdn.example.test", "cdn")])["ids"][0]
    store.save_quality_address(node_id, "8.8.8.8")
    with store.connect(write=True) as db:
        db.execute("INSERT INTO ip_quality_scores(ip,score) VALUES(?,?)", ("8.8.8.8", 95))

    assert store.summary()["high_ip_quality"] == 1


def test_relay_mode_respects_explicit_status_and_defaults_to_passed(tmp_path):
    store = Store(tmp_path)
    store.initialize()
    node_ids = store.import_nodes([
        parse_one("turn://failed.example.test:3478", "turn"),
        parse_one("turn://partial.example.test:3478", "turn"),
        parse_one("turn://passed.example.test:3478", "turn"),
    ])["ids"]
    task_id = store.create_task("detect", {})
    for node_id, status in zip(node_ids, ("failed", "partial", "passed"), strict=True):
        store.save_result(node_id, task_id, {
            "scope": "turn:relay", "level": "full", "status": status,
            "latency": None, "speed": None, "success_rate": None, "jitter": None, "score": None,
            "data": {"target": {"relay_mode": "tcp"}, "samples": []},
        })
    store.finish_task(task_id, "completed", {})

    failed = store.list_nodes({"workspace": "turn", "relay_mode": "tcp", "status": "failed"}, -1)
    partial = store.list_nodes({"workspace": "turn", "relay_mode": "tcp", "status": "partial"}, -1)
    default = store.list_nodes({"workspace": "turn", "relay_mode": "tcp"}, -1)
    assert [row["id"] for row in failed["items"]] == [node_ids[0]]
    assert [row["id"] for row in partial["items"]] == [node_ids[1]]
    assert [row["id"] for row in default["items"]] == [node_ids[2]]


def test_retain_nodes_uses_one_snapshot_and_backs_up_before_write_lock(tmp_path, monkeypatch):
    store = Store(tmp_path)
    store.initialize()
    node_ids = store.import_nodes([
        parse_one("192.0.2.1", "cdn"), parse_one("192.0.2.2", "cdn"),
    ])["ids"]
    filters = {"workspace": "cdn", "ids": [node_ids[0]]}
    original_list_nodes = store.list_nodes
    original_backup = store.backup
    observed_connections = []
    backup_calls = []

    def checked_list_nodes(*args, connection=None, **kwargs):
        assert connection is not None
        observed_connections.append(connection)
        return original_list_nodes(*args, connection=connection, **kwargs)

    def checked_backup():
        assert not store._write_lock.locked()
        backup_calls.append(True)
        return original_backup()

    monkeypatch.setattr(store, "list_nodes", checked_list_nodes)
    monkeypatch.setattr(store, "backup", checked_backup)
    preview = store.retain_nodes(filters, None, mode="delete")
    assert (preview["kept"], preview["removed"]) == (1, 1)

    result = store.retain_nodes(filters, preview["token"], mode="delete")
    assert (result["kept"], result["removed"]) == (1, 1)
    assert backup_calls == [True]
    assert len(observed_connections) == 3
    assert store.get_node(node_ids[1]) is None


async def test_task_deduplication_ignores_mapping_insertion_order(tmp_path):
    store = Store(tmp_path)
    store.initialize()
    manager = TaskManager(store)
    first = {"filters": {"workspace": "turn", "protocol": ["turn", "turns"]}, "ids": [1, 2]}
    reordered = {"ids": [1, 2], "filters": {"protocol": ["turn", "turns"], "workspace": "turn"}}

    first_id = await manager.enqueue("detect", first)
    second_id = await manager.enqueue("detect", reordered)

    assert second_id == first_id
