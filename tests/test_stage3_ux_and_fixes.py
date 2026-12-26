from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from nodemaster import __main__ as main_mod
from nodemaster.api import create_app
from nodemaster.cli import run_cli
from nodemaster.db import SCHEMA
from nodemaster.jobs import TaskManager
from nodemaster.nodes import parse_one
from nodemaster.store import Store


def test_u02_patch_node_and_batch_metadata_modes(tmp_path: Path):
    app = create_app(tmp_path)
    with TestClient(app) as client:
        # Import a TURN node with auth and a CDN node
        imp = client.post("/api/import", json={
            "content": "turn://olduser:oldpass@1.1.1.1:3478?transport=udp#MyTurn",
            "kind": "nodes",
            "format": "txt",
        }).raise_for_status().json()
        turn_id = imp["ids"][0]

        imp2 = client.post("/api/import", json={
            "content": "turn://other:pass@8.8.8.8:3478?transport=udp#OtherTurn",
            "kind": "nodes",
            "format": "txt",
        }).raise_for_status().json()
        other_id = imp2["ids"][0]

        # PATCH name, port, transport, notes, tags, and update auth password without exposing secret
        patched = client.patch(f"/api/nodes/{turn_id}", json={
            "name": "RenamedTurn",
            "port": 3479,
            "transport": "tcp",
            "notes": "primary relay",
            "tags": ["alpha", "beta"],
            "auth_username": "newuser",
            "auth_password": "newpass",
        }).raise_for_status().json()
        assert patched["name"] == "RenamedTurn"
        assert patched["port"] == 3479
        assert patched["transport"] == "tcp"
        assert patched["notes"] == "primary relay"
        assert patched["tags"] == ["alpha", "beta"]
        assert patched["has_auth"] is True

        # Verify updated credentials persisted and stale original URI was cleared
        cfg = client.post(f"/api/nodes/{turn_id}/configuration").raise_for_status().json()
        assert cfg["config"]["username"] == "newuser"
        assert cfg["config"]["password"] == "newpass"
        assert cfg["original"] is None

        # Clear auth credentials cleanly
        cleared = client.patch(f"/api/nodes/{turn_id}", json={"clear_auth": True}).raise_for_status().json()
        assert cleared["has_auth"] is False
        cfg2 = client.post(f"/api/nodes/{turn_id}/configuration").raise_for_status().json()
        assert "username" not in cfg2["config"]
        assert "password" not in cfg2["config"]

        # Duplicate identity conflict returns 409
        conflict = client.patch(f"/api/nodes/{turn_id}", json={
            "host": "8.8.8.8",
            "port": 3478,
            "transport": "udp",
            "auth_username": "other",
            "auth_password": "pass",
        })
        assert conflict.status_code == 409

        # Batch metadata: remove tag, replace tags, and clear_notes
        client.post("/api/nodes/actions", json={
            "ids": [turn_id],
            "action": "metadata",
            "tags": ["alpha"],
            "tag_mode": "remove",
        }).raise_for_status()
        after_remove = client.get(f"/api/nodes/{turn_id}").raise_for_status().json()
        assert after_remove["tags"] == ["beta"]
        assert after_remove["notes"] == "primary relay"

        client.post("/api/nodes/actions", json={
            "ids": [turn_id, other_id],
            "action": "metadata",
            "tags": ["gamma"],
            "tag_mode": "replace",
            "clear_notes": True,
        }).raise_for_status()
        after_replace = client.get(f"/api/nodes/{turn_id}").raise_for_status().json()
        assert after_replace["tags"] == ["gamma"]
        assert after_replace["notes"] == ""


def test_u05_turn_echo_check_accepts_unsaved_draft_without_mutating_db(tmp_path: Path, monkeypatch):
    import nodemaster.api as api_mod

    observed = []

    async def fake_check(cfg):
        observed.append((cfg.relay_mode, cfg.relay_tcp_host, cfg.relay_tcp_port, cfg.relay_host))
        return {"status": "passed", "latency_ms": 12.5}

    monkeypatch.setattr(api_mod, "check_relay_target", fake_check)
    app = create_app(tmp_path)
    with TestClient(app) as client:
        before = client.get("/api/settings").raise_for_status().json()
        assert before["relay_tcp_host"] == "1.1.1.1"

        # Draft check probes cp.cloudflare.com:443 without persisting to settings
        res = client.post("/api/turn/echo-check", json={
            "relay_mode": "tcp",
            "relay_tcp_host": "cp.cloudflare.com",
            "relay_tcp_port": 443,
            "relay_tcp_probe": "tls",
        }).raise_for_status().json()
        assert res["status"] == "passed"
        assert observed[-1] == ("tcp", "cp.cloudflare.com", 443, "")

        # Saved DB settings remain untouched
        after = client.get("/api/settings").raise_for_status().json()
        assert after["relay_tcp_host"] == "1.1.1.1"
        assert after["relay_tcp_port"] == 80

        # Empty body keeps legacy behavior (uses saved settings)
        res2 = client.post("/api/turn/echo-check").raise_for_status().json()
        assert res2["status"] == "passed"
        assert observed[-1] == ("tcp", "1.1.1.1", 80, "")

        # Invalid draft returns 422
        bad = client.post("/api/turn/echo-check", json={"relay_tcp_port": 99999})
        assert bad.status_code == 422


def test_u06_schedule_persists_last_run_and_restores_interval_across_restart(tmp_path: Path):
    app = create_app(tmp_path)
    with TestClient(app) as client:
        created = client.post("/api/schedules", json={
            "name": "daily-check",
            "kind": "refresh",
            "minutes": 1440,
            "enabled": True,
            "options": {},
        }).raise_for_status().json()
        sid = created["id"]

        # Trigger manual run -> records last_run_at & last_task_id
        run_res = client.post(f"/api/schedules/{sid}/run").raise_for_status().json()
        tid = run_res["task_id"]

        plans = client.get("/api/schedules").raise_for_status().json()
        row = next(p for p in plans if p["id"] == sid)
        assert row["last_task_id"] == tid
        assert row["last_run_at"] is not None
        assert row["next_run_at"] is not None

        # Simulate last_run_at 10 hours ago, then restart app -> next_run_at should be ~14h from now (NOT 24h)
        ten_hours_ago = (datetime.now(UTC) - timedelta(hours=10)).isoformat(timespec="milliseconds")
        app.state.store.record_schedule_run(sid, tid, ten_hours_ago)

    app2 = create_app(tmp_path)
    with TestClient(app2) as client2:
        plans2 = client2.get("/api/schedules").raise_for_status().json()
        row2 = next(p for p in plans2 if p["id"] == sid)
        assert row2["last_run_at"] == ten_hours_ago
        next_dt = datetime.fromisoformat(row2["next_run_at"])
        hours_until = (next_dt - datetime.now(UTC)).total_seconds() / 3600.0
        assert 13.5 <= hours_until <= 14.5


def test_u07_retain_nodes_reports_gist_protected_count(tmp_path: Path):
    store = Store(tmp_path)
    store.initialize()
    ids = store.import_nodes([
        parse_one("1.1.1.1:443", "cdn"),
        parse_one("1.0.0.1:443", "cdn"),
        parse_one("8.8.8.8:443", "cdn"),
    ])["ids"]
    scope = "a" * 64
    store.set_gist_active(scope, [ids[1], ids[2]])

    # Filter matches only ids[0]; ids[1] and ids[2] are gist_active protected
    flt = {"workspace": "cdn", "q": "1.1.1.1"}
    preview_disable = store.retain_nodes(flt, None, mode="disable")
    assert preview_disable["kept"] == 3
    assert preview_disable["removed"] == 0
    assert preview_disable["gist_protected_count"] == 2

    preview_delete = store.retain_nodes(flt, None, mode="delete")
    assert preview_delete["kept"] == 1
    assert preview_delete["removed"] == 2
    assert preview_delete["gist_protected_count"] == 2


def test_b18_get_source_masked_redacts_credentials_and_query(tmp_path: Path):
    app = create_app(tmp_path)
    with TestClient(app) as client:
        src = client.post("/api/sources", json={
            "name": "Remote List",
            "kind": "cdn",
            "format": "txt",
            "content": "https://example.com/sub/ips.txt?token=supersecret123",
            "enabled": True,
        }).raise_for_status().json()
        detail = client.get(f"/api/sources/{src['id']}").raise_for_status().json()
        assert detail["name"] == "Remote List"
        assert "supersecret123" not in detail["input_preview"]
        assert "example.com/sub/ips.txt" in detail["input_preview"]

        inline = client.post("/api/sources", json={
            "name": "Inline TURN",
            "kind": "nodes",
            "format": "txt",
            "content": "turn://alice:secretpw@1.1.1.1:3478?transport=udp",
            "enabled": True,
        }).raise_for_status().json()
        inline_detail = client.get(f"/api/sources/{inline['id']}").raise_for_status().json()
        assert "secretpw" not in inline_detail["input_preview"]
        assert "***@" in inline_detail["input_preview"]
        assert inline_detail["input_lines"] == 1


def test_p11_task_detail_include_results_false_omits_results_array(tmp_path: Path):
    app = create_app(tmp_path)
    with TestClient(app) as client:
        store = app.state.store
        tid = store.create_task("detect", {"group": "cdn"})
        store.finish_task(tid, "completed", {
            "results": [{"node_id": 1, "status": "passed"}, {"node_id": 2, "status": "failed"}],
            "details": [],
        })
        full = client.get(f"/api/tasks/{tid}").raise_for_status().json()
        assert len(full["report"]["results"]) == 2

        light = client.get(f"/api/tasks/{tid}?include_results=false").raise_for_status().json()
        assert "results" not in light["report"]
        assert light["report"]["results_omitted"] is True
        assert light["report"]["results_count"] == 2


def test_u10_cli_import_infers_cdn_vs_nodes_when_kind_omitted(tmp_path: Path):
    app = create_app(tmp_path)
    cdn_file = tmp_path / "cdn.txt"
    cdn_file.write_text("# comment\n1.1.1.1:443\n1.0.0.1:443\n", encoding="utf-8")
    turn_file = tmp_path / "turn.txt"
    turn_file.write_text("turn://1.1.1.1:3478?transport=udp\n", encoding="utf-8")

    with TestClient(app) as client:
        assert run_cli(["import", "--file", str(cdn_file)], client=client) == 0
        assert run_cli(["import", "--file", str(turn_file)], client=client) == 0

        cdn_nodes = client.get("/api/nodes?workspace=cdn").raise_for_status().json()["items"]
        turn_nodes = client.get("/api/nodes?workspace=turn").raise_for_status().json()["items"]
        assert len(cdn_nodes) == 2
        assert len(turn_nodes) == 1


def test_u04_instance_running_opens_healthy_workbench_and_returns_zero(tmp_path: Path, monkeypatch):
    (tmp_path / ".runtime.json").write_text(
        json.dumps({"port": 19999, "url": "http://127.0.0.1:19999", "pid": 12345}),
        encoding="utf-8",
    )
    opened: list[str] = []

    class FakeResp:
        status = 200
        def __enter__(self): return self
        def __exit__(self, *args): return False

    class FakeOpener:
        def open(self, url, timeout=1.5):
            assert url == "http://127.0.0.1:19999/api/health"
            return FakeResp()

    monkeypatch.setattr(main_mod.urllib.request, "build_opener", lambda *a, **kw: FakeOpener())
    monkeypatch.setattr(main_mod.webbrowser, "open", lambda url: opened.append(url) or True)
    monkeypatch.setenv("NODEMASTER_OPEN_BROWSER", "1")
    assert main_mod._open_running_instance(tmp_path) is True
    assert opened == ["http://127.0.0.1:19999"]

    # When NODEMASTER_OPEN_BROWSER=0, still returns True without launching browser
    opened.clear()
    monkeypatch.setenv("NODEMASTER_OPEN_BROWSER", "0")
    assert main_mod._open_running_instance(tmp_path) is True
    assert opened == []


def test_p12_task_manager_activity_callback_and_cancel_active(tmp_path: Path):
    store = Store(tmp_path)
    store.initialize()
    ids = store.import_nodes([parse_one("1.1.1.1:443", "cdn"), parse_one("1.0.0.1:443", "cdn")])["ids"]
    events: list[dict] = []
    release = asyncio.Event()
    entered = asyncio.Event()

    async def slow_probe(node, settings, level):
        entered.set()
        await release.wait()
        return {
            "scope": "cdn:http", "level": "http", "status": "passed",
            "latency": 10.0, "speed": 20.0, "success_rate": 100.0, "jitter": 1.0, "score": 95.0,
            "data": {"samples": [{"success": True, "resolved_ip": node.host}]},
        }

    async def _run():
        mgr = TaskManager(store, probe=slow_probe, on_activity=lambda snap: events.append(dict(snap)))
        await mgr.start()
        try:
            tid = await mgr.enqueue("detect", {"group": "cdn", "ids": ids})
            await asyncio.wait_for(entered.wait(), timeout=3.0)
            assert any(e["active_count"] >= 1 for e in events)
            cancelled = await mgr.cancel_active()
            assert cancelled >= 1
            for _ in range(50):
                row = store.task(tid)
                if row and row["state"] == "cancelled":
                    break
                await asyncio.sleep(0.05)
            assert store.task(tid)["state"] == "cancelled"
            assert events[-1]["active_count"] == 0
        finally:
            release.set()
            await mgr.close()

    asyncio.run(_run())


def test_schema_migration_10_schedules_columns(tmp_path: Path):
    store = Store(tmp_path)
    store.initialize()
    with store.connect() as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == len(SCHEMA)
        cols = {row["name"] for row in db.execute("PRAGMA table_info(schedules)")}
        assert {"last_run_at", "last_task_id"}.issubset(cols)


def test_bs301_update_node_invalidates_stale_results_and_enforces_protocol_guards(tmp_path: Path):
    app = create_app(tmp_path)
    with TestClient(app) as client:
        store = app.state.store
        imp = client.post("/api/import", json={
            "content": "1.1.1.1:443\n",
            "kind": "cdn",
            "format": "txt",
        }).raise_for_status().json()
        nid = imp["ids"][0]

        # Seed a completed passing result + recommendation for 1.1.1.1:443
        tid = store.create_task("detect", {"group": "cdn"})
        rid = store.save_result(nid, tid, {
            "scope": "cdn:http", "level": "http", "status": "passed",
            "latency": 12.0, "speed": 80.0, "success_rate": 100.0, "jitter": 1.0, "score": 98.0,
            "data": {"samples": [{"success": True, "resolved_ip": "1.1.1.1", "cdn_colo": "HKG"}]},
        })
        store.finish_task(tid, "completed", {
            "results": [{"node_id": nid, "status": "passed"}],
            "recommendations": [{"scope": "cdn:http", "node_id": nid, "result_id": rid, "rank": 1}],
            "recommendation_scopes": ["cdn:http"],
        })
        assert client.get("/api/suggestions?group=cdn&mode=overall").raise_for_status().json()["total"] == 1

        # CDN protocol guards: reject auth_* and non-tcp transport
        assert client.patch(f"/api/nodes/{nid}", json={"auth_password": "secret"}).status_code == 422
        assert client.patch(f"/api/nodes/{nid}", json={"transport": "udp"}).status_code == 422

        # Metadata-only edit (name/notes/tags) preserves passed status and recommendations
        meta = client.patch(f"/api/nodes/{nid}", json={"name": "HK-CDN", "notes": "keep"}).raise_for_status().json()
        assert meta["status"] == "passed" and meta["score"] == 98.0
        assert client.get("/api/suggestions?group=cdn&mode=overall").raise_for_status().json()["total"] == 1

        # Endpoint edit (host change) MUST invalidate latest_id, results, recommendations, and old quality_ip
        edited = client.patch(f"/api/nodes/{nid}", json={"host": "8.8.8.8"}).raise_for_status().json()
        assert edited["status"] == "untested"
        assert edited["score"] is None
        assert edited["rank"] is None
        assert edited["quality_ip"] == "8.8.8.8"
        assert client.get("/api/suggestions?group=cdn&mode=overall").raise_for_status().json()["total"] == 0


def test_bs302_get_source_masked_redacts_json_yaml_and_rfc7065_secrets(tmp_path: Path):
    app = create_app(tmp_path)
    with TestClient(app) as client:
        for name, fmt, content, secret_val in [
            ("JsonSrc", "json", '[{"protocol":"turn","host":"1.1.1.1","port":3478,"username":"u1","password":"JsonSecret99"}]', "JsonSecret99"),
            ("YamlSrc", "yaml", "- protocol: turn\n  host: 1.1.1.1\n  port: 3478\n  password: YamlSecret88\n", "YamlSecret88"),
            ("Rfc7065Src", "txt", "turn:bob:RfcSecret77@1.1.1.1:3478?transport=udp", "RfcSecret77"),
        ]:
            src = client.post("/api/sources", json={
                "name": name, "kind": "nodes", "format": fmt, "content": content, "enabled": True,
            }).raise_for_status().json()
            detail = client.get(f"/api/sources/{src['id']}").raise_for_status().json()
            assert secret_val not in detail["input_preview"], f"{name} leaked secret in {detail['input_preview']}"


def test_bs303_region_desc_and_tested_sort_order(tmp_path: Path):
    app = create_app(tmp_path)
    with TestClient(app) as client:
        store = app.state.store
        imp = client.post("/api/import", json={
            "content": "1.1.1.1:443\n1.0.0.1:443\n8.8.8.8:443\n",
            "kind": "cdn",
            "format": "txt",
        }).raise_for_status().json()
        n1, n2, n3 = imp["ids"]
        # Seed edge locations HK (n1), US (n2), and leave n3 untested with higher id
        t1 = store.create_task("detect", {"group": "cdn"})
        store.save_result(n1, t1, {
            "scope": "cdn:http", "level": "http", "status": "passed",
            "latency": 10.0, "speed": 50.0, "success_rate": 100.0, "jitter": 1.0, "score": 90.0,
            "data": {"samples": [{"success": True, "resolved_ip": "1.1.1.1", "cdn_colo": "HKG"}]},
        })
        store.finish_task(t1, "completed", {"results": [{"node_id": n1, "status": "passed"}]})

        t2 = store.create_task("detect", {"group": "cdn"})
        store.save_result(n2, t2, {
            "scope": "cdn:http", "level": "http", "status": "passed",
            "latency": 20.0, "speed": 40.0, "success_rate": 100.0, "jitter": 1.0, "score": 85.0,
            "data": {"samples": [{"success": True, "resolved_ip": "1.0.0.1", "cdn_colo": "LAX"}]},
        })
        store.finish_task(t2, "completed", {"results": [{"node_id": n2, "status": "passed"}]})

        # Region ASC -> HK before US; Region DESC -> US before HK (NULLs last in both)
        asc = client.get("/api/nodes?workspace=cdn&sort=region&ascending=true").raise_for_status().json()["items"]
        desc = client.get("/api/nodes?workspace=cdn&sort=region&ascending=false").raise_for_status().json()["items"]
        assert [row["id"] for row in asc] == [n1, n2, n3]
        assert [row["id"] for row in desc] == [n2, n1, n3]

        # sort=tested DESC -> most recently tested n2 first, then n1, then untested n3 last
        by_tested = client.get("/api/nodes?workspace=cdn&sort=tested&ascending=false").raise_for_status().json()["items"]
        assert [row["id"] for row in by_tested] == [n2, n1, n3]
