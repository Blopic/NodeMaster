"""Regression tests for concurrent edits, task polling, and query cost."""
import asyncio
import json
import sqlite3
from contextlib import contextmanager

import pytest
from fastapi.testclient import TestClient

from nodemaster.api import create_app
from nodemaster.config import Settings
from nodemaster.jobs import TaskManager
from nodemaster.nodes import parse_one
from nodemaster.store import Store


def sample():
    return dict(scope="cdn:test", level="http", status="passed", score=88, latency=40, jitter=0,
                speed=10, success_rate=100, data={"samples": []})


def test_task_progress_does_not_decode_large_fields(tmp_path, monkeypatch):
    app = create_app(tmp_path)
    with TestClient(app) as client:
        store = app.state.store
        ident = store.create_task("detect", {"ids": list(range(1, 4001))})
        store.task_event(ident, "started", {"note": "event"})
        store.finish_task(ident, "completed", {"results": [sample()] * 2000, "note": "preserved"})
        loads = json.loads
        decoded_lengths = []

        def traced(value, *args, **kwargs):
            decoded_lengths.append(len(value))
            return loads(value, *args, **kwargs)

        monkeypatch.setattr(json, "loads", traced)
        path = f"/api/tasks/{ident}"
        progress = client.get(path + "?progress_only=true").raise_for_status().json()
        assert progress["state"] == "completed" and progress["progress_only"]
        assert not {"report", "options", "events"} & progress.keys()
        assert client.get("/api/tasks?progress_only=true").json()[0] == progress
        assert max(decoded_lengths) < 1000
        assert client.get("/api/tasks/99999?progress_only=true").status_code == 404
        light = client.get(path + "?include_results=false").raise_for_status().json()
        assert light["report"] == {"results_omitted": True, "results_count": 2000, "note": "preserved"}
        assert light["events"][0]["data"] == {"note": "event"}
        assert len(light["options"]["ids"]) == 4000
        assert max(decoded_lengths) < 40000
        assert len(client.get(path).json()["report"]["results"]) == 2000


def test_progress_and_events_do_not_evict_settings_and_rankings(tmp_path, monkeypatch):
    store = Store(tmp_path)
    store.initialize()
    other = Store(tmp_path)
    other.initialize()
    ident = store.create_task("detect", {})
    original = store.get_settings_model()
    store.get_provider_keys(("ipinfo",))
    version = store.write_version
    with monkeypatch.context() as patch:
        def unexpected(*args, **kwargs):
            pytest.fail("a pure progress update invalidated the settings cache")
        patch.setattr(store, "connect", unexpected)
        other.task_event(ident, "progress", {"done": 1})
        other.task_update(ident, done=1, total=2)
        assert store.write_version == version
        assert store.get_settings_model() is original
        assert store.get_provider_keys(("ipinfo",)) == {"ipinfo": ""}
    other.finish_task(ident, "completed", {})
    assert store.write_version > version
    assert store.get_settings_model() is original
    other.set_settings({"app": Settings(top_n=42).model_dump()}, {"ipinfo_key": "test-value"})
    assert store.get_settings_model().top_n == 42
    assert store.get_provider_keys(("ipinfo",)) == {"ipinfo": "test-value"}


async def test_stage_and_progress_are_atomic(tmp_path):
    store = Store(tmp_path)
    store.initialize()
    ident = store.create_task("refresh", {})
    manager = TaskManager(store)
    progress = dict(total=0, done=0, succeeded=0, failed=0)
    await manager.plan_step(ident, progress, "refresh", 2)
    await manager.advance(ident, progress, True, "source_refresh", {"source": 1})
    with store.connect(write=True) as db:
        db.execute("""CREATE TRIGGER fail_event BEFORE INSERT ON task_events
                      BEGIN SELECT RAISE(ABORT,'event write error'); END""")
    with pytest.raises(sqlite3.IntegrityError):
        await manager.advance(ident, progress, False, "source_refresh", {"source": 2})
    task = store.task(ident)
    assert task["done"] == progress["done"] == 1
    assert task["failed"] == progress["failed"] == 0
    assert task["events"][0]["data"]["done"] == 1


@pytest.mark.parametrize("change", [{"host": "192.0.2.55"}, {"port": 8443}, {"notes": "edited"}])
async def test_inflight_result_does_not_follow_an_edited_endpoint(tmp_path, change):
    store = Store(tmp_path)
    store.initialize()
    nid = store.import_nodes([parse_one("192.0.2.1", "cdn")])["ids"][0]
    changed = False

    async def probe(node, settings, level):
        nonlocal changed
        if not changed:
            assert store.update_node(nid, change)
            changed = True
        return sample()

    manager = TaskManager(store, probe=probe)
    tid = store.create_task("detect", {"ids": [nid]})
    await manager.execute(tid, asyncio.Event())
    task = store.task(tid)
    assert changed and task["state"] == "completed"
    row = store.list_nodes({"ids": [nid]})["items"][0]
    assert "fingerprint" not in json.dumps(task)
    if "notes" in change:
        assert row["status"] == "passed" and task["succeeded"] == 1
    else:
        assert row["status"] == "untested" and row["rank"] is None and store.history(nid) == []
        assert task["done"] == 1 and task["succeeded"] == 0
        assert task["report"]["results"][0]["status"] == "skipped"


def test_batch_insert_avoids_per_result_lookup_and_is_idempotent(tmp_path, monkeypatch):
    store = Store(tmp_path)
    store.initialize()
    ids = store.import_nodes([parse_one(f"192.0.2.{i}", "cdn") for i in range(1, 41)])["ids"]
    task1, task2 = (store.create_task("detect", {}) for _ in range(2))
    original = store.connect
    selects = []

    @contextmanager
    def traced(*args, **kwargs):
        with original(*args, **kwargs) as db:
            db.set_trace_callback(lambda sql: selects.append(sql) if sql.strip().upper().startswith("SELECT") else None)
            yield db

    monkeypatch.setattr(store, "connect", traced)
    batch = [(nid, task, sample()) for nid in ids for task in (task1, task2)]
    first = store.save_results_batch(batch + [batch[0], (99999, task1, sample())])
    assert len(set(first[:-2])) == 80 and first[-2:] == [first[0], None]
    assert store.save_results_batch(batch) == first[:-2]
    assert len(selects) <= 6



def test_relay_filter_reads_payloads_for_only_the_visible_page(tmp_path, monkeypatch):
    store = Store(tmp_path)
    store.initialize()
    ids = store.import_nodes([parse_one(f"turn://node{i}.example.test:3478") for i in range(20)])["ids"]
    for mode, status, state in (("echo", "passed", "completed"), ("stun", "failed", "completed"),
                                ("tcp", "passed", "completed"), ("tcp", "failed", "interrupted")):
        task = store.create_task("detect", {})
        store.save_results_batch([(nid, task, {**sample(), "level": "full", "status": status,
                                    "data": {"target": {"relay_mode": mode}, "samples": []}}) for nid in ids])
        store.finish_task(task, state, {})
    original = store.relay_capabilities
    fetched = []

    def trace(node_ids, **kwargs):
        fetched.extend(node_ids)
        return original(node_ids, **kwargs)

    monkeypatch.setattr(store, "relay_capabilities", trace)
    page = store.list_nodes({"relay_mode": "tcp"}, limit=4, offset=4)
    assert page["total"] == len(ids) and [r["id"] for r in page["items"]] == ids[::-1][4:8]
    assert fetched == ids[::-1][4:8]
    assert store.list_nodes({"relay_mode": "echo"})["total"] == 0
    assert store.list_nodes({"relay_mode": "udp", "status": ["failed", "partial"]})["total"] == len(ids)
    assert store.list_nodes({"relay_mode": "stun", "status": "failed"})["total"] == len(ids)


def test_region_filter_paginates_before_decoding_tags_and_keeps_unbounded_offset(tmp_path, monkeypatch):
    store = Store(tmp_path)
    store.initialize()
    ids = store.import_nodes([parse_one(f"192.0.2.{i}", "cdn") for i in range(1, 81)])["ids"]
    task = store.create_task("detect", {})
    store.save_results_batch([(nid, task, {**sample(), "score": nid}) for nid in ids])
    store.finish_task(task, "completed", {})
    with store.connect(write=True) as db:
        db.execute("UPDATE nodes SET tags=?", ('["distinct tag"]',))
        db.executemany("UPDATE results SET edge_location=? WHERE node_id=?",
                       ((json.dumps({"country": "JP" if nid % 2 else "SG"}), nid) for nid in ids))
    loads = json.loads
    decoded_tags = []

    def trace(value, *args, **kwargs):
        if value == '["distinct tag"]':
            decoded_tags.append(value)
        return loads(value, *args, **kwargs)

    monkeypatch.setattr(json, "loads", trace)
    filters = {"workspace": "cdn", "per_region_limit": 5, "sort": "score", "region_latency_limits": "JP:40,SG:42"}
    page = store.list_nodes(filters, 3, 2)
    assert [row["id"] for row in page["items"]] == ids[::-1][2:5]
    assert page["total"] == 10 and page["regions"] == [{"country": "JP", "count": 5}, {"country": "SG", "count": 5}]
    assert len(decoded_tags) == 3
    assert [row["id"] for row in store.list_nodes(filters, -1, 5)["items"]] == ids[::-1][5:10]
    assert store.list_nodes(filters, 4, 200)["items"] == []
    assert store.list_nodes({**filters, "region_latency_limits": "JP:0, SG:0"})["filter_diagnostics"]["filtered"] == 80


def test_detail_queries_share_one_read_snapshot(tmp_path, monkeypatch):
    app = create_app(tmp_path)
    with TestClient(app) as client:
        store = app.state.store
        nid = store.import_nodes([parse_one("8.8.8.8", "cdn")])["ids"][0]
        store.save_quality("8.8.8.8", "dbip", "passed", {"country": "US"}, {})
        task = store.create_task("detect", {})
        store.save_result(nid, task, sample())
        store.finish_task(task, "completed", {})
        original = store.connect
        readers = []

        @contextmanager
        def traced(*args, **kwargs):
            with original(*args, **kwargs) as db:
                if not kwargs.get("write"):
                    readers.append(db)
                yield db

        monkeypatch.setattr(store, "connect", traced)
        detail = client.get(f"/api/nodes/{nid}").raise_for_status().json()
        assert detail["quality"]["location"]["country"] == "US"
        assert detail["history"][0]["task_id"] == task
        assert len(readers) == 1
        assert not client.get(f"/api/nodes/{nid}?start=2099-05-01").json()["history"]
        assert client.get("/api/nodes/100000").status_code == 404


async def test_quality_resolution_batches_writes_and_skips_changed_hosts(tmp_path, monkeypatch):
    store = Store(tmp_path)
    store.initialize()
    ids = store.import_nodes([parse_one(f"cdn.example.test:{i}", "cdn") for i in range(443, 463)])['ids']
    nodes = store.select_probe_nodes({}, include_location=True)
    original = store.connect
    calls, writes = [], []

    @contextmanager
    def traced(*args, **kwargs):
        with original(*args, **kwargs) as db:
            if kwargs.get("write"):
                writes.append(db)
            yield db

    async def resolve(host):
        calls.append(host)
        store.update_node(ids[0], {"host": "other.example.test"})
        monkeypatch.setattr(store, "connect", traced)
        return "8.8.8.8"

    manager = TaskManager(store, resolve_quality=resolve)
    assert await manager.quality_addresses(nodes) == (["8.8.8.8"], set())
    assert calls == ["cdn.example.test"]
    assert store.node_address(ids[0], "other.example.test") is None
    assert all(store.node_address(i, "cdn.example.test") == "8.8.8.8" for i in ids[1:])
    assert len(writes) == 1


def test_single_quality_lookup_reports_node_change_during_dns(tmp_path, monkeypatch):
    import httpx
    app = create_app(tmp_path)
    with TestClient(app) as client:
        store = app.state.store
        nid = store.import_nodes([parse_one("initial.example.test", "cdn")])["ids"][0]

        async def resolve(host):
            store.update_node(nid, {"host": "changed.example.test"})
            return ["8.8.8.8"]

        async def fake_lookup(self, url, **kwargs):
            return httpx.Response(200, request=httpx.Request('GET', url), json={"countryCode": "US"})

        monkeypatch.setattr("nodemaster.api.resolve_public", resolve)
        monkeypatch.setattr(httpx.AsyncClient, "get", fake_lookup)
        response = client.post(f"/api/nodes/{nid}/ip-quality")
        assert response.status_code == 409
        assert store.node_address(nid, "changed.example.test") is None


@pytest.mark.parametrize("flag,value", [("--poll", "0"), ("--poll", "-1"), ("--timeout", "nan"),
                                          ("--timeout", "inf"), ("--http-timeout", "-1")])
def test_cli_invalid_durations_do_not_enqueue_tasks(flag, value, capsys):
    import httpx
    from nodemaster.cli import run_cli

    requests = []

    def serve(request):
        requests.append(request)
        return httpx.Response(200, json={"task_id": 1, "state": "completed"})

    with httpx.Client(base_url="http://testserver", transport=httpx.MockTransport(serve)) as client:
        assert run_cli(["run", "refresh", "--wait", flag, value], client=client) == 2
        assert not requests
        assert flag in capsys.readouterr().err


def test_cli_wait_preserves_json_and_limits_poll_timeout(monkeypatch, capsys):
    import httpx
    from nodemaster import cli

    requests = []
    elapsed = [0.0]
    monkeypatch.setattr(cli, "monotonic", lambda: elapsed[0])
    monkeypatch.setattr(cli, "sleep", lambda seconds: elapsed.__setitem__(0, elapsed[0] + seconds))

    def serve(request):
        requests.append(request)
        brief = request.url.params.get("progress_only") == "true"
        state = "running" if len(requests) == 1 else "completed"
        return httpx.Response(200, json={"id": 1, "state": state, **(
            {"progress_only": True} if brief else {"report": {"results": [1, 2]}})})

    with httpx.Client(base_url="http://testserver", transport=httpx.MockTransport(serve)) as client:
        assert cli.run_cli(["task", "1", "--wait", "--timeout", "0.2", "--poll", "10"], client=client) == 3
        assert len(requests) == 1 and requests[0].extensions["timeout"]["read"] <= .2
        assert elapsed[0] == pytest.approx(.2)
        assert "超时" in capsys.readouterr().err
        assert cli.run_cli(["task", "1", "--wait", "--json"], client=client) == 0
        assert json.loads(capsys.readouterr().out)["report"]["results"] == [1, 2]
        assert cli.run_cli(["task", "1"], client=client) == 0
        assert [r.url.params.get("progress_only") for r in requests] == ["true", "true", None, "true"]


async def test_diagnostics_and_progress_share_the_result_commit(tmp_path, monkeypatch):
    store = Store(tmp_path)
    store.initialize()
    store.set_settings({"app": Settings(two_stage_speedtest=False).model_dump()})
    ids = store.import_nodes([parse_one(f"192.0.2.{i}", "cdn") for i in range(1, 9)])["ids"]
    original = store.connect
    commits = []

    @contextmanager
    def trace(*args, **kwargs):
        with original(*args, **kwargs) as db:
            if kwargs.get("write"):
                sql = []
                commits.append(sql)
                db.set_trace_callback(sql.append)
            yield db

    async def probe(node, settings, level):
        if node.id == ids[0]:
            raise OSError("offline")
        return {**sample(), "status": "failed", "data": {"samples": [{"success": False, "error": "timeout"}]}}

    tid = store.create_task("detect", {"ids": ids})
    monkeypatch.setattr(store, "connect", trace)
    await TaskManager(store, probe=probe).execute(tid, asyncio.Event())
    task = store.task(tid)
    assert task["done"] == task["failed"] == len(ids)
    events = [row["event"] for row in task["events"]]
    assert events.count("node_error") == 1 and events.count("diagnostic") == len(ids) - 1
    assert events.count("progress") == len(ids)
    assert "_node_events" not in json.dumps(task)
    diagnostic_writes = [queries for queries in commits if any("'diagnostic'" in q or "'node_error'" in q for q in queries)]
    assert diagnostic_writes and all(any("INSERT INTO results" in q for q in queries) for queries in diagnostic_writes)
