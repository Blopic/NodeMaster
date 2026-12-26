"""Release 0.4.0: regression checks for state changes between user actions."""
import asyncio
import base64
from concurrent.futures import ThreadPoolExecutor
from threading import Event

import pytest
from fastapi.testclient import TestClient

from nodemaster.api import create_app
from nodemaster.cli import _infer_import_kind
from nodemaster.nodes import parse_one, parse_payload
from nodemaster.store import Store


@pytest.fixture
def store(tmp_path):
    db = Store(tmp_path)
    db.initialize()
    return db


def test_csv_auto_import_preserves_protocol_and_metadata():
    text = ('\ufeff"protocol","host","port","tags","notes"\n'
            '"turn","relay.example.com","3478","a,b","test, text"\n')
    for protocol in ("turn", "cdn"):
        csv = text.replace('"turn"', f'"{protocol}"')
        rows, errors = parse_payload(csv, "auto", _infer_import_kind(csv, "auto"))
        assert not errors
        assert (rows[0].protocol, rows[0].tags, rows[0].notes) == (protocol, ["a", "b"], "test, text")
    assert _infer_import_kind("ip,port\n192.0.2.1,443", "csv") == "cdn"


def test_retain_delete_requires_new_preview_when_protected_ids_change(store):
    ids = store.import_nodes([parse_one(f"192.0.2.{i}", "cdn") for i in range(1, 4)])["ids"]
    filters = {"workspace": "cdn", "q": "192.0.2.1"}
    store.set_gist_active("a" * 64, [ids[1]])
    preview = store.retain_nodes(filters, None, mode="delete")
    assert preview["gist_protected_count"] == 1
    store.set_gist_active("a" * 64, [ids[2]])
    with pytest.raises(LookupError, match="重新预览"):
        store.retain_nodes(filters, preview["token"], mode="delete")
    assert store.list_nodes({})["total"] == 3


def test_schedule_history_cleanup_keeps_timestamp_but_removes_task_link(store):
    plan = store.save_schedule(dict(name="daily", kind="refresh", minutes=1440, enabled=True, options={}))
    task = store.create_task("refresh", {})
    store.finish_task(task, "completed", {})
    then = "2020-01-01T00:00:00+00:00"
    store.record_schedule_run(plan, task, then)
    with store.connect(write=True) as db:
        db.execute("UPDATE tasks SET finished=? WHERE id=?", (then, task))
        db.execute("UPDATE task_events SET time=? WHERE task_id=?", (then, task))
    store.clean_history(30, 30, 2)
    with store.connect() as db:
        assert db.execute("SELECT id FROM tasks WHERE id=?", (task,)).fetchone() is None
    row = store.schedules()[0]
    assert row["last_run_at"] == then and row["last_task_id"] is None


@pytest.mark.parametrize("reason", ["quarantine", "manual", "retain"])
def test_endpoint_change_resets_only_automatic_disablement(store, reason):
    node = store.import_nodes([parse_one("192.0.2.1", "cdn")])["ids"][0]
    with store.connect(write=True) as db:
        db.execute("UPDATE nodes SET enabled=0,disabled_by=?,lifecycle='quarantined' WHERE id=?", (reason, node))
    assert store.update_node(node, {"host": "192.0.2.2"})
    with store.connect() as db:
        row = db.execute("SELECT lifecycle,enabled,disabled_by FROM nodes WHERE id=?", (node,)).fetchone()
    expected = ("active", 1, None) if reason == "quarantine" else ("active", 0, reason)
    assert tuple(row) == expected


def test_tested_sort_applies_before_region_cap(store):
    ids = store.import_nodes([parse_one(f"192.0.2.{i}", "cdn") for i in range(1, 4)])["ids"]
    task = store.create_task("detect", {})
    for node, score in zip(ids, [95, 40]):
        store.save_result(node, task, {"scope": "cdn:test", "level": "http", "status": "passed",
                                      "latency": 30, "score": score, "data": {"samples": []}})
    store.finish_task(task, "completed", {})
    with store.connect(write=True) as db:
        db.execute("UPDATE results SET tested='2020-01-01' WHERE node_id=?", (ids[0],))
    for ascending, expected in [(True, ids[0]), (False, ids[1])]:
        rows = store.list_nodes({"sort": "tested", "per_region_limit": 1, "ascending": ascending})["items"]
        assert [r["id"] for r in rows] == [expected]

    newest = store.list_nodes({"sort": "recent", "per_region_limit": 1})["items"]
    assert [r["id"] for r in newest] == [ids[-1]]


def test_cli_recognizes_encoded_subscriptions():
    encoded = base64.b64encode(b"stun:one.example.org\nturns:two.example.org\n").decode()
    assert _infer_import_kind(encoded, "auto") == "nodes"
    assert _infer_import_kind("192.0.2.5", "auto") == "cdn"


def test_gist_protection_cannot_follow_a_different_endpoint(store):
    node = store.import_nodes([parse_one("192.0.2.1", "cdn")])["ids"][0]
    store.set_gist_active("a" * 64, [node])
    assert store.update_node(node, {"notes": "same endpoint"})
    with pytest.raises(LookupError, match="Gist"):
        store.update_node(node, {"host": "192.0.2.2"})
    assert store.get_node(node).host == "192.0.2.1"
    store.set_gist_active("a" * 64, [])
    assert store.update_node(node, {"host": "192.0.2.2"})


@pytest.mark.parametrize("action", ["delete", "pause"])
def test_manual_run_cannot_reactivate_changed_schedule(tmp_path, monkeypatch, action):
    app = create_app(tmp_path)
    plan = dict(name="daily", kind="refresh", minutes=1440, enabled=True, options={})
    with TestClient(app) as client, ThreadPoolExecutor(max_workers=2) as pool:
        ident = client.post("/api/schedules", json=plan).raise_for_status().json()["id"]
        path = f"/api/schedules/{ident}"
        ready, proceed = Event(), Event()
        enqueue = app.state.manager.enqueue

        async def delayed(*args, **kwargs):
            ready.set()
            assert await asyncio.to_thread(proceed.wait, 5)
            return await enqueue(*args, **kwargs)

        monkeypatch.setattr(app.state.manager, "enqueue", delayed)
        run = pool.submit(client.post, path + "/run")
        assert ready.wait(5)
        if action == "delete":
            edit = pool.submit(client.delete, path)
        else:
            edit = pool.submit(client.put, path, json={**plan, "enabled": False})
        try:
            edit.result(timeout=0.5)
        except TimeoutError:
            pass  # Serialized updates may wait for the manual run to finish.
        finally:
            proceed.set()
        run.result(timeout=5).raise_for_status()
        edit.result(timeout=5).raise_for_status()
        job = app.state.scheduler.get_job(f"schedule-{ident}")
        if action == "delete":
            assert job is None
        else:
            assert job is not None and job.next_run_time is None
