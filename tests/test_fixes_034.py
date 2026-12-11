import asyncio
from datetime import UTC, datetime, timedelta
import json
import os

import httpx
import pytest
from fastapi import HTTPException
from fastapi.testclient import TestClient

from nodemaster import cli
from nodemaster.api import create_app, read_limited_body
from nodemaster.config import Settings
from nodemaster.jobs import TaskManager
from nodemaster.nodes import parse_one
from nodemaster.store import Store


def test_exit_url_rejects_idna_and_ambiguous_numeric_hosts():
    for bad in (
        "https://127\u30020.0.1/",
        "https://127.1/",
        "https://0177.0.0.1/",
        "https://0x7f.1/",
        "https://2130706433/",
        "https://localhost/",
        "https://192.168.1.1/",
        "https://api.ipify.org:8443/",
        "https://user:pass@api.ipify.org/",
        "https://api.ipify.org/#frag",
    ):
        with pytest.raises(ValueError):
            Settings(exit_url=bad)

    for good in (
        "https://api.ipify.org?format=json",
        "https://1.1.1.1/cdn-cgi/trace",
        "https://[2606:4700:4700::1111]/cdn-cgi/trace",
        "https://123.example.com/ip",
    ):
        assert Settings(exit_url=good).exit_url == good


def test_pid_alive_and_runtime_port_precedence(tmp_path, monkeypatch):
    assert cli._pid_alive(os.getpid()) is True
    assert cli._pid_alive(0) is False
    assert cli._pid_alive(-1) is False
    assert cli._pid_alive(True) is False
    assert cli._pid_alive("123") is False

    runtime_dir = tmp_path / "rt"
    runtime_dir.mkdir()
    runtime_file = runtime_dir / ".runtime.json"
    runtime_file.write_text(json.dumps({"pid": os.getpid(), "port": 8766, "url": "http://127.0.0.1:8766"}), encoding="utf-8")

    monkeypatch.setenv("NODEMASTER_DATA_DIR", str(runtime_dir))
    monkeypatch.delenv("NODEMASTER_URL", raising=False)
    monkeypatch.setenv("NODEMASTER_PORT", "8765")
    # Alive .runtime.json must take precedence over NODEMASTER_PORT fallback.
    assert cli.default_base_url() == "http://127.0.0.1:8766"

    # Explicit NODEMASTER_URL takes highest precedence.
    monkeypatch.setenv("NODEMASTER_URL", "http://127.0.0.1:9999/")
    assert cli.default_base_url() == "http://127.0.0.1:9999"

    # Stale dead PID falls back to NODEMASTER_PORT.
    monkeypatch.delenv("NODEMASTER_URL", raising=False)
    monkeypatch.setattr(cli, "_pid_alive", lambda pid: False)
    assert cli.default_base_url() == "http://127.0.0.1:8765"


def test_clean_history_archive_stale_preserves_recovery_records(tmp_path):
    store = Store(tmp_path)
    store.initialize()
    store.set_settings({"app": Settings(update_policy="archive_stale", stale_days=30, history_retention_days=7).model_dump()})
    node_id = store.import_nodes([parse_one("192.0.2.42", "cdn")])["ids"][0]
    scope = "cdn:test"
    now = datetime.now(UTC)

    t1 = store.create_task("detect", {})
    t2 = store.create_task("detect", {})
    t3 = store.create_task("detect", {})
    with store.connect(write=True) as db:
        for tid, days_ago, status in (
            (t1, 30.5, "failed"),
            (t2, 10.0, "passed"),
            (t3, 1.0, "failed"),
        ):
            ts = (now - timedelta(days=days_ago)).isoformat()
            db.execute("UPDATE tasks SET state='completed', created=?, finished=? WHERE id=?", (ts, ts, tid))
            cur = db.execute(
                "INSERT INTO results(task_id, node_id, scope, level, status, score, tested, data) VALUES(?, ?, ?, 'http', ?, 0, ?, '{}')",
                (tid, node_id, scope, status, ts),
            )
            if tid == t3:
                db.execute("UPDATE nodes SET latest_id=? WHERE id=?", (cur.lastrowid, node_id))

    assert store.stale_candidates(scope, [node_id], 30) == []
    store.clean_history(quality_days=30, history_days=7, backup_keep=5)
    # 10-day recovery record inside stale_days+1 window must survive so node is not misclassified as stale.
    assert store.stale_candidates(scope, [node_id], 30) == []


async def test_read_limited_body_streams_and_aborts_early():
    yielded = 0

    class FakeRequest:
        headers: dict[str, str] = {}

        async def stream(self):
            nonlocal yielded
            for _ in range(10):
                yielded += 1
                yield b"a" * 600

    with pytest.raises(HTTPException) as exc:
        await read_limited_body(FakeRequest(), max_bytes=1024, message="请求过大")
    assert exc.value.status_code == 413
    assert exc.value.detail == "请求过大"
    assert yielded == 2


async def test_concurrent_patch_settings_do_not_lose_updates(tmp_path):
    app = create_app(tmp_path)
    async with app.router.lifespan_context(app):
        transport = httpx.ASGITransport(app=app, client=("127.0.0.1", 50000))
        async with httpx.AsyncClient(transport=transport, base_url="http://127.0.0.1:8765") as client:
            r1, r2 = await asyncio.gather(
                client.patch("/api/settings", json={"attempts": 4, "provider_keys": {"ipinfo": True}, "offline_geo": {}}),
                client.patch("/api/settings", json={"retries": 3}),
            )
            assert r1.status_code == 200 and r2.status_code == 200
            final = (await client.get("/api/settings")).json()
            assert final["attempts"] == 4
            assert final["retries"] == 3


def test_suggestion_filter_preset_roundtrip(tmp_path):
    with TestClient(create_app(tmp_path)) as client:
        res = client.put("/api/suggestions/filter-preset?group=cdn", json={"mode": "overall", "filters": {"max_latency": 200}})
        assert res.status_code == 200
        got = client.get("/api/suggestions/filter-preset?group=cdn").raise_for_status().json()
        assert got == {"mode": "overall", "filters": {"max_latency": 200.0}}


async def test_task_manager_completed_commit_not_overwritten_on_close(tmp_path):
    store = Store(tmp_path)
    store.initialize()
    store.import_nodes([parse_one("192.0.2.88", "cdn")])

    async def probe(node, settings, level):
        return {"scope": "cdn:test", "level": "http", "status": "passed", "data": {"latency_ms": 20.0}}

    manager = TaskManager(store, probe=probe)
    await manager.start()

    loop = asyncio.get_running_loop()
    finished_event_entered = asyncio.Event()
    orig_task_event = store.task_event

    def slow_finished_event(task_id, kind, data):
        if kind == "finished":
            loop.call_soon_threadsafe(finished_event_entered.set)
            import time
            time.sleep(0.15)
        return orig_task_event(task_id, kind, data)

    store.task_event = slow_finished_event  # type: ignore[method-assign]

    ident = await manager.enqueue("detect", {"group": "cdn"})
    await asyncio.wait_for(finished_event_entered.wait(), timeout=5)
    await manager.close()

    row = store.task(ident)
    assert row is not None and row["state"] == "completed"
