import asyncio
import sqlite3
from datetime import UTC, datetime
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread
from time import monotonic, sleep

import pytest
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient

from nodemaster.api import create_app
from nodemaster.config import Settings
from nodemaster.db import SCHEMA
from nodemaster.jobs import TaskManager
from nodemaster.nodes import parse_one
from nodemaster.store import Store


def example_result(node, delay, status="passed"):
    return {"scope": "cdn:local", "level": "http", "status": status, "latency": delay, "speed": 5,
            "success_rate": 100 if status == "passed" else 0, "jitter": 1, "score": 80 if status == "passed" else None,
            "data": {"samples": [{"resolved_ip": node.host}]}}


async def until(store, task, expected):
    async with asyncio.timeout(4):
        while store.task(task)["state"] != expected:
            await asyncio.sleep(0.01)
    return store.task(task)


async def test_rounds_rank_keep_history_and_report_changes(tmp_path):
    store = Store(tmp_path)
    store.initialize()
    store.set_settings({"app": Settings(two_stage_speedtest=False).model_dump()})
    ids = store.import_nodes([parse_one(ip, "cdn") for ip in ("192.0.2.1", "192.0.2.2")])["ids"]
    delays = {"192.0.2.1": 20, "192.0.2.2": 35}
    first = True

    async def probe(node, settings, level):
        return example_result(node, delays[node.host], "passed" if first or node.id == ids[0] else "failed")

    manager = TaskManager(store, probe=probe)
    await manager.start()
    try:
        one = await manager.enqueue("detect", {"group": "cdn"})
        assert (await until(store, one, "completed"))["report"]["comparison"][0]["new"] == 2
        assert store.list_nodes({"recommended": True})["total"] == 2
        first = False
        delays["192.0.2.1"] = 90
        two = await manager.enqueue("detect", {"group": "cdn"})
        report = (await until(store, two, "completed"))["report"]["comparison"][0]
        assert report["worse"] == 1 and report["lost"] == 1
        assert store.list_nodes({"recommended": True})["total"] == 1
        assert len(store.history(ids[0])) == 2
    finally:
        await manager.close()


@pytest.mark.parametrize("policy", ["top", "keep", "threshold"])
async def test_partial_and_failed_rounds_do_not_discard_other_recommendations(tmp_path, policy):
    store = Store(tmp_path)
    store.initialize()
    store.set_settings({"app": Settings(update_policy=policy, top_n=2, two_stage_speedtest=False).model_dump()})
    ids = store.import_nodes([parse_one(f"192.0.2.{i}", "cdn") for i in (1, 2)])["ids"]
    delays = {ids[0]: 20, ids[1]: 50}
    failure_ids = set()

    async def probe(node, settings, level):
        return example_result(node, delays[node.id], "failed" if node.id in failure_ids else "passed")

    def recommendations():
        return {item["id"]: item["rank"] for item in store.list_nodes({"recommended": True})["items"]}

    manager = await TaskManager(store, probe=probe).start()
    try:
        full = await manager.enqueue("detect", {"group": "cdn"})
        await until(store, full, "completed")
        assert recommendations() == {ids[0]: 1, ids[1]: 2}

        delays[ids[0]] = 70
        partial = await manager.enqueue("detect", {"ids": [ids[0]]})
        round_two = await until(store, partial, "completed")
        assert recommendations() == {ids[1]: 1, ids[0]: 2}
        comparison = round_two["report"]["comparison"][0]
        assert comparison["disappeared"] == 1
        assert {change["node_id"]: (change["previous_rank"], change["rank"])
                for change in comparison["rank_changes"]} == {ids[0]: (1, 2), ids[1]: (2, 1)}

        failure_ids.update(ids)
        failed = await manager.enqueue("detect", {"group": "cdn"})
        round_three = await until(store, failed, "completed")
        assert round_three["report"]["comparison"][0]["recommendations_kept"]
        assert round_three["report"]["comparison"][0]["lost"] == 2
        assert recommendations() == {}
        assert store.task(partial)["report"]["recommendations"] == round_two["report"]["recommendations"]
        assert len(store.history(ids[0])) == 3
    finally:
        await manager.close()


async def test_workflow_and_batch_quality_only_query_distinct_public_addresses(tmp_path):
    store = Store(tmp_path)
    store.initialize()
    source_id = store.add_source("Configured TURN source", "turn", "txt", "turn://turn.example.test", 10)
    public = "2606:4700::1111"
    calls = []

    async def refresh(ident):
        assert ident == source_id
        imported = store.import_nodes([parse_one("turn://turn.example.test"), parse_one("turn://127.0.0.1")], ident)
        return {**imported, "status": "passed"}

    async def probe(node, settings, level):
        assert level == "full" and node.protocol == "turn"
        result = example_result(node, 20)
        samples = (["2606:4700:0:0:0:0:0:1111", public, "not-an-ip", "ff02::1"]
                   if node.host == "turn.example.test" else [node.host])
        return {**result, "level": level, "data": {"samples": [{"resolved_ip": ip} for ip in samples]}}

    async def quality(address, *, force=False, turn_type=False):
        assert turn_type
        calls.append((address, force))
        return {"status": "passed", "calls": 1}

    manager = await TaskManager(store, probe=probe, source_refresh=refresh, quality=quality).start()
    try:
        workflow = await manager.enqueue("workflow", {"group": "turn", "level": "full", "source_ids": [source_id]})
        await asyncio.wait_for(manager.queue.join(), 4)
        task = store.task(workflow)
        assert tuple(task[key] for key in ("state", "total", "done", "succeeded", "failed")) == ("completed", 4, 4, 4, 0), task
        assert {item["ip"] for item in task["report"]["details"] if "ip" in item} == {public}
        assert calls == [(public, False)]

        batch = await manager.enqueue("quality", {"source_ids": [source_id], "only_expired": False})
        await asyncio.wait_for(manager.queue.join(), 4)
        task = store.task(batch)
        assert tuple(task[key] for key in ("state", "total", "done", "succeeded", "failed")) == ("completed", 1, 1, 1, 0), task
        assert calls == [(public, False), (public, True)]
    finally:
        await manager.close()


async def test_concurrency_cancellation_and_recovery(tmp_path):
    store = Store(tmp_path)
    store.initialize()
    store.set_settings({"app": Settings(cdn_concurrency=2).model_dump()})
    store.import_nodes([parse_one(f"192.0.2.{i}", "cdn") for i in range(1, 7)])
    ghost = store.create_task("detect", {})
    active = 0
    two_started = asyncio.Event()

    async def probe(node, settings, level):
        nonlocal active
        active += 1
        if active == 2:
            two_started.set()
        try:
            await asyncio.sleep(60)
        finally:
            active -= 1

    manager = TaskManager(store, probe=probe)
    await manager.start()
    assert store.task(ghost)["state"] == "interrupted"
    try:
        ident = await manager.enqueue("detect", {"group": "cdn"})
        async with asyncio.timeout(4):
            await two_started.wait()
        assert active == 2
        queued = await manager.enqueue("detect", {"group": "turn"})
        other = await manager.enqueue("detect", {"group": "turn"})
        assert queued == other
        assert await manager.cancel(queued)
        assert await manager.cancel(ident)
        await until(store, ident, "cancelled")
        assert active == 0 and store.task(queued)["state"] == "cancelled"
        assert store.list_nodes({"status": "untested"})["total"] == 6
    finally:
        await manager.close()


async def test_single_node_task_runs_while_batch_task_is_blocked(tmp_path):
    store = Store(tmp_path)
    store.initialize()
    store.set_settings({"app": Settings(two_stage_speedtest=False).model_dump()})
    ids = store.import_nodes([parse_one(f"192.0.2.{index}", "cdn") for index in (1, 2)])["ids"]
    heavy_started = asyncio.Event()
    release_heavy = asyncio.Event()

    async def probe(node, settings, level):
        if node.host == "192.0.2.2":
            heavy_started.set()
            await release_heavy.wait()
        return example_result(node, 20)

    manager = await TaskManager(store, probe=probe).start()
    try:
        heavy = await manager.enqueue("detect", {"group": "cdn"})
        await asyncio.wait_for(heavy_started.wait(), 2)
        light = await manager.enqueue("detect", {"ids": [ids[0]]})
        assert (await until(store, light, "completed"))["succeeded"] == 1
        assert store.task(heavy)["state"] == "running"
    finally:
        release_heavy.set()
        await manager.close()


async def test_batch_detection_groups_result_and_progress_event_writes(tmp_path):
    store = Store(tmp_path)
    store.initialize()
    store.set_settings({"app": Settings(two_stage_speedtest=False).model_dump()})
    store.import_nodes([parse_one(f"192.0.2.{index}", "cdn") for index in (1, 2, 3)])
    result_batches = []
    event_batches = []
    run_async = store.run_async

    async def record_batches(operation, *args, **kwargs):
        if operation.__name__ == "save_results_batch":
            result_batches.append(len(args[0]))
        elif operation.__name__ == "task_events_batch":
            event_batches.append(len(args[1]))
        return await run_async(operation, *args, **kwargs)

    store.run_async = record_batches

    async def probe(node, settings, level):
        return example_result(node, 20)

    manager = await TaskManager(store, probe=probe).start()
    try:
        ident = await manager.enqueue("detect", {"group": "cdn"})
        assert (await until(store, ident, "completed"))["succeeded"] == 3
        assert result_batches == [3]
        assert event_batches == [3]
    finally:
        await manager.close()


async def test_completed_task_is_not_returned_by_in_flight_deduplication(tmp_path):
    store = Store(tmp_path)
    store.initialize()
    manager = await TaskManager(store).start()
    try:
        first = await manager.enqueue("detect", {})
        await until(store, first, "completed")
        second = await manager.enqueue("detect", {})
        assert second != first
        assert (await until(store, second, "completed"))["id"] == second
    finally:
        await manager.close()


async def test_concurrent_enqueues_deduplicate_before_creating_rows(tmp_path):
    store = Store(tmp_path)
    store.initialize()
    manager = TaskManager(store)
    create_started = asyncio.Event()
    release_create = asyncio.Event()
    create_calls = 0
    run_async = store.run_async

    async def gated_run_async(operation, *args, **kwargs):
        nonlocal create_calls
        if operation.__name__ == "create_task":
            create_calls += 1
            create_started.set()
            await release_create.wait()
        return await run_async(operation, *args, **kwargs)

    store.run_async = gated_run_async
    try:
        options = {"group": "cdn"}
        first = asyncio.create_task(manager.enqueue("detect", options))
        await create_started.wait()
        second = asyncio.create_task(manager.enqueue("detect", options))
        await asyncio.sleep(0)
        calls_before_release = create_calls
        release_create.set()
        first_id, second_id = await asyncio.gather(first, second)
        assert calls_before_release == 1
        assert create_calls == 1
        assert first_id == second_id
    finally:
        release_create.set()
        await manager.close()


async def test_close_waits_for_in_progress_enqueue_to_register_task(tmp_path):
    store = Store(tmp_path)
    store.initialize()
    manager = TaskManager(store)
    create_started = asyncio.Event()
    release_create = asyncio.Event()
    run_async = store.run_async

    async def gated_run_async(operation, *args, **kwargs):
        if operation.__name__ == "create_task":
            create_started.set()
            await release_create.wait()
        return await run_async(operation, *args, **kwargs)

    store.run_async = gated_run_async
    enqueue = asyncio.create_task(manager.enqueue("detect", {"group": "cdn"}))
    await create_started.wait()
    closing = asyncio.create_task(manager.close())
    await asyncio.sleep(0)
    release_create.set()
    ident = await enqueue
    await closing
    assert store.task(ident)["state"] == "interrupted"


async def test_cancel_keeps_last_completed_snapshot_and_partial_history(tmp_path):
    store = Store(tmp_path)
    store.initialize()
    ids = store.import_nodes([parse_one(f"192.0.2.{i}", "cdn") for i in (1, 2)])["ids"]
    store.set_settings({"app": Settings(cdn_concurrency=1, two_stage_speedtest=False).model_dump()})
    block = asyncio.Event()
    is_second_round = False

    async def probe(node, settings, level):
        if not is_second_round:
            return example_result(node, 20)
        if node.id == ids[0]:
            block.set()
            await asyncio.Future()
        return example_result(node, None, "failed")

    manager = await TaskManager(store, probe=probe).start()
    try:
        await until(store, await manager.enqueue("detect", {}), "completed")
        is_second_round = True
        ident = await manager.enqueue("detect", {})
        await asyncio.wait_for(block.wait(), 2)
        async with asyncio.timeout(2):
            while store.task(ident)["done"] != 1:
                await asyncio.sleep(0.01)
        assert store.task(ident)["done"] == 1
        assert await manager.cancel(ident)
        await until(store, ident, "cancelled")
        assert store.list_nodes({"status": "passed", "recommended": True})["total"] == 2
        history = store.history(ids[1])
        assert [row["task_state"] for row in history] == ["cancelled", "completed"]
        assert [row["status"] for row in history] == ["failed", "passed"]
    finally:
        await manager.close()


def test_v1_upgrade_preserves_history_recovers_current_and_backfills_quality(tmp_path):
    store = Store(tmp_path)
    (tmp_path / "local.key").write_bytes(Fernet.generate_key())
    with sqlite3.connect(store.path) as db:
        db.executescript(SCHEMA[0])
        db.executescript("""
          PRAGMA user_version=1;
          INSERT INTO nodes VALUES(1,'old','test','turn','test.invalid',3478,'udp','secret','','[]','2026-11-01',1,NULL,2);
          INSERT INTO tasks(id,kind,state,options,created) VALUES(1,'detect','completed','{}','2026-11-01'),(2,'detect','cancelled','{}','2026-11-02');
          INSERT INTO results(id,node_id,task_id,scope,level,status,data,tested) VALUES
            (1,1,1,'turn:test','standard','passed','{"samples":[{"resolved_ip":"8.8.8.8"}]}','2026-11-01'),
            (2,1,2,'turn:test','standard','failed','{}','2026-11-02');
          INSERT INTO recommendations VALUES('turn:test',1,1,1);
          INSERT INTO quality_checks(ip,provider,checked,status,data,raw) VALUES
            ('8.8.8.8','abuseipdb','2026-11-01','passed','{"abuse_risk":25}','{}');
        """)
    store.initialize()
    store.initialize()
    with store.connect() as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == len(SCHEMA)
    rows = store.list_nodes({"recommended": True, "min_quality_score": 80})["items"]
    assert [(row["id"], row["rank"], row["quality_score"]) for row in rows] == [(1, 1, 85)]
    assert [row["task_state"] for row in store.history(1)] == ["cancelled", "completed"]
    assert store.node_address(1, "test.invalid") == "8.8.8.8"


async def test_auto_pause_requires_long_failures_and_a_working_control_in_same_round(tmp_path):
    store = Store(tmp_path)
    store.initialize()
    store.set_settings({"app": Settings(update_policy="archive_stale", stale_days=30,
                                               two_stage_speedtest=False).model_dump()})
    ids = store.import_nodes([parse_one(f"192.0.2.{i}", "cdn") for i in (1, 2, 3)])["ids"]
    old = store.create_task("detect", {})
    store.save_result(ids[0], old, example_result(parse_one("192.0.2.1", "cdn"), None, "failed"))
    store.finish_task(old, "completed", {})
    with store.connect(write=True) as db:
        db.execute("UPDATE results SET tested='2020-01-01T00:00:00+00:00' WHERE task_id=?", (old,))
    passed = set()

    async def probe(node, settings, level):
        return example_result(node, 10, "passed" if node.id in passed else "failed")

    manager = await TaskManager(store, probe=probe).start()
    try:
        await until(store, await manager.enqueue("detect", {}), "completed")
        assert store.list_nodes({"enabled": True})["total"] == 3
        passed.add(ids[2])
        done = await until(store, await manager.enqueue("detect", {}), "completed")
        assert done["report"]["auto_disabled"] == [ids[0]]
        assert store.list_nodes({"enabled": False})["items"][0]["id"] == ids[0]
        assert len(store.history(ids[0])) == 3
        assert store.node_action([ids[0]], "enable", []) == 1
    finally:
        await manager.close()


def test_api_import_filter_export_secrets_and_cross_origin(tmp_path):
    with TestClient(create_app(tmp_path, allowed_hosts=["testserver"])) as client:
        payload = {"content": "turn://alice:secret-value@turn.example.org\nturns:turn.example.org", "format": "txt"}
        assert client.post("/api/import", json=payload, headers={"Origin": "https://cross-site.test"}).status_code == 403
        reply = client.post("/api/import", json=payload)
        assert reply.status_code == 200 and reply.json()["added"] == 2
        assert client.post("/api/import", json=payload).json()["duplicates"] == 2
        item = client.get("/api/nodes?protocol=turn").json()["items"][0]
        ident = item["id"]
        assert "secret-value" not in str(item) and "secret-value" not in client.get(f"/api/nodes/{ident}").text
        safe = client.post("/api/export", json={"format": "json", "filters": {"ids": [ident]}})
        assert safe.status_code == 200 and "secret-value" not in safe.text
        assert "secret-value" not in client.post("/api/export", json={"format": "json", "sensitive": True}).text
        assert "secret-value" in client.post("/api/export", json={"format": "json", "sensitive": True, "confirm": True}).text
        assert client.put("/api/settings", json={"ipinfo_key": "secret-api"}).status_code == 200
        assert "secret-api" not in client.get("/api/settings").text
        assert client.post("/api/nodes/actions", json={"ids": [ident], "action": "delete"}).status_code == 400
        assert client.post("/api/nodes/actions", json={"ids": [ident], "action": "delete", "confirm": True}).json()["changed"] == 1
        assert (tmp_path / "backups").is_dir()


def test_ip_quality_filter_and_export_use_reputation_not_probe_score(tmp_path):
    app = create_app(tmp_path)
    with TestClient(app) as client:
        report = client.post("/api/import", json={"kind": "cdn", "content": "1.1.1.1\n8.8.8.8\n9.9.9.9"}).raise_for_status().json()
        store = app.state.store
        task = store.create_task("detect", {})
        store.save_result(report["ids"][1], task, example_result(parse_one("8.8.8.8", "cdn"), 10))
        store.finish_task(task, "completed", {})
        store.save_quality("1.1.1.1", "ipinfo", "passed", {"vpn": False}, {})
        store.save_quality("8.8.8.8", "abuseipdb", "passed", {"abuse_risk": 80}, {})
        store.save_quality("1.1.1.1", "ipinfo", "timeout", {}, {})

        filtered = client.get("/api/nodes?min_quality_score=75").raise_for_status().json()
        assert [(item["host"], item["quality_score"], item["score"]) for item in filtered["items"]] == [("1.1.1.1", 100, None)]
        exported = client.post("/api/export", json={"format": "json", "filters": {"min_quality_score": 75}}).raise_for_status().json()
        assert [row["host"] for row in exported] == ["1.1.1.1"]
        assert client.get("/api/summary").raise_for_status().json()["high_ip_quality"] == 1


def wait_for_task(client, ident):
    deadline = monotonic() + 5
    while monotonic() < deadline:
        task = client.get(f"/api/tasks/{ident}").json()
        if task["state"] not in {"queued", "running"}:
            return task
        sleep(0.02)
    raise AssertionError(f"task {ident} did not finish")


def test_default_api_probe_uses_source_and_records_http_result(tmp_path):
    class Handler(BaseHTTPRequestHandler):
        def do_GET(self):
            if self.headers["Host"].startswith("example.test") and self.path == "/health":
                self.send_response(200)
                self.end_headers()
                self.wfile.write(b"okay")
            else:
                self.send_error(404)

    with ThreadingHTTPServer(("127.0.0.1", 0), Handler) as server:
        worker = Thread(target=server.serve_forever, daemon=True)
        worker.start()
        try:
            with TestClient(create_app(tmp_path)) as client:
                assert client.put("/api/settings", json={"cdn_scheme": "http", "cdn_domain": "example.test",
                    "cdn_path": "/health", "cdn_port": server.server_port, "attempts": 1, "retries": 0}).is_success
                imported = client.post("/api/import", json={"name": "Local fixture", "kind": "cdn",
                    "content": "localhost#本机域名"}).json()
                assert client.get(f"/api/nodes?source={imported['source_id']}").json()["total"] == 1
                client.post("/api/import", json={"kind": "cdn", "content": "127.0.0.1:1"}).raise_for_status()
                job = client.post("/api/tasks", json={"group": "cdn", "source_ids": [imported["source_id"]]})
                task = wait_for_task(client, job.raise_for_status().json()["task_id"])
                assert (task["state"], task["total"], task["succeeded"]) == ("completed", 1, 1), task
                detail = client.get(f"/api/nodes/{imported['ids'][0]}").json()
                assert detail["history"][0]["status"] == "passed"
                assert detail["history"][0]["data"]["samples"][0]["resolved_ip"] == "127.0.0.1"
        finally:
            server.shutdown()
            worker.join(timeout=2)


def test_schedule_runs_on_event_loop_and_recovers_paused_state(tmp_path):
    plan = {"name": "本地计划", "kind": "detect", "minutes": 60, "cron": "0 9 * * *",
            "options": {"group": "cdn", "level": "quick"}}
    app = create_app(tmp_path)
    with TestClient(app) as client:
        ident = client.post("/api/schedules", json=plan).raise_for_status().json()["id"]
        job = app.state.scheduler.get_job(f"schedule-{ident}")
        assert job.next_run_time.astimezone().hour == 9
        assert job.trigger.timezone == datetime.now().astimezone().tzinfo
        async def trigger():
            job.modify(next_run_time=datetime.now(UTC))
        client.portal.call(trigger)
        deadline = monotonic() + 5
        while monotonic() < deadline and not client.get("/api/tasks").json():
            sleep(0.02)
        tasks = client.get("/api/tasks").json()
        assert tasks and wait_for_task(client, tasks[0]["id"])["state"] == "completed"
        assert client.put(f"/api/schedules/{ident}", json={**plan, "enabled": False}).is_success
    restarted = create_app(tmp_path)
    with TestClient(restarted) as client:
        assert restarted.state.scheduler.get_job(f"schedule-{ident}").next_run_time is None
        assert client.delete(f"/api/schedules/{ident}").is_success
        assert restarted.state.scheduler.get_job(f"schedule-{ident}") is None


def test_import_and_search_do_not_probe_and_explicit_fast_batch_covers_all_matches(tmp_path):
    checked = []

    async def probe(node, settings, level):
        checked.append((node.host, settings.attempts, settings.retries, settings.download_bytes))
        return {"scope": "cdn:test", "level": "http", "status": "passed", "data": {}}

    with TestClient(create_app(tmp_path, probe=probe)) as client:
        client.put("/api/settings", json={"max_candidates": 1, "auto_test_new": True}).raise_for_status()
        imported = client.post("/api/import", json={"name": "Batch", "kind": "cdn",
            "content": "test-one.example.com\ntest-two.example.com\ntest-three.example.com"}).raise_for_status().json()
        assert imported["added"] == 3
        assert client.get("/api/nodes?q=test-").raise_for_status().json()["total"] == 3
        assert client.get("/api/tasks").raise_for_status().json() == []
        assert not checked
        manual = client.post("/api/tasks", json={"kind": "detect", "group": "cdn", "ids": [imported["ids"][0]]})
        assert wait_for_task(client, manual.raise_for_status().json()["task_id"])["succeeded"] == 1
        assert checked == [("test-one.example.com", 2, 1, 262144)]
        checked.clear()
        batch = client.post("/api/tasks", json={"kind": "detect", "group": "cdn", "filters": {"q": "test-"}, "fast": True})
        assert wait_for_task(client, batch.raise_for_status().json()["task_id"])["succeeded"] == 3
        expected_hosts = [f"test-{name}.example.com" for name in ("one", "three", "two")]
        assert sorted(checked) == sorted(
            [(host, 1, 0, 1) for host in expected_hosts] +
            [(host, 1, 0, 65_536) for host in expected_hosts]
        )


async def test_cdn_batch_uses_light_preflight_and_independent_download_limit(tmp_path):
    store = Store(tmp_path)
    store.initialize()
    store.set_settings({"app": Settings(cdn_concurrency=3, download_concurrency=1, attempts=2).model_dump()})
    nodes = [parse_one(f"192.0.2.{n}", "cdn") for n in (1, 2, 3)]
    store.import_nodes(nodes)
    calls = []
    active_preflight = active_downloads = max_preflight = max_downloads = 0

    async def probe(node, settings, level):
        nonlocal active_preflight, active_downloads, max_preflight, max_downloads
        is_preflight = settings.download_bytes == 1
        calls.append((node.host, settings.download_bytes, settings.attempts, settings.retries))
        if is_preflight:
            active_preflight += 1
            max_preflight = max(max_preflight, active_preflight)
        else:
            active_downloads += 1
            max_downloads = max(max_downloads, active_downloads)
        try:
            await asyncio.sleep(0.02)
        finally:
            if is_preflight:
                active_preflight -= 1
            else:
                active_downloads -= 1
        passed = not (node.host == '192.0.2.3' and is_preflight)
        return {
            'scope': 'cdn:batch', 'level': level, 'status': 'passed' if passed else 'failed',
            'latency': 5 if is_preflight else 20, 'speed': None if is_preflight else 12,
            'success_rate': 100 if passed else 0, 'jitter': None, 'score': 80 if passed else None,
            'data': {'samples': [{'success': passed, 'resolved_ip': node.host,
                                  'download_bytes': settings.download_bytes}]},
        }

    manager = await TaskManager(store, probe=probe).start()
    try:
        task_id = await manager.enqueue('detect', {'group': 'cdn'})
        await asyncio.wait_for(manager.queue.join(), 4)
        task = store.task(task_id)
    finally:
        await manager.close()

    assert sorted(calls) == [
        ('192.0.2.1', 1, 1, 0), ('192.0.2.1', 262144, 2, 1),
        ('192.0.2.2', 1, 1, 0), ('192.0.2.2', 262144, 2, 1),
        ('192.0.2.3', 1, 1, 0),
    ]
    assert max_preflight == 3
    assert max_downloads == 1
    assert (task['state'], task['done'], task['succeeded'], task['failed']) == ('completed', 3, 2, 1)


def test_quality_lookup_resolves_untested_domain_without_pinging_node(tmp_path, monkeypatch):
    resolved = []

    async def resolve(host):
        resolved.append(host)
        return ["8.8.8.8"]

    monkeypatch.setattr("nodemaster.api.resolve_public", resolve)
    with TestClient(create_app(tmp_path)) as client:
        client.put("/api/settings", json={"quality_dbip_enabled": False}).raise_for_status()
        node_id = client.post("/api/import", json={"kind": "cdn", "content": "dns.google"}).raise_for_status().json()["ids"][0]
        assert client.get(f"/api/nodes/{node_id}").json()["quality_ip"] is None
        assert resolved == []
        result = client.post(f"/api/nodes/{node_id}/ip-quality").raise_for_status().json()
        assert (result["address"], result["status"], result["calls"]) == ("8.8.8.8", "no_providers", 0)
        assert resolved == ["dns.google"]
        assert client.get("/api/tasks").json() == []
