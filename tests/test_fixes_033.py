import json
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from fastapi.testclient import TestClient

from nodemaster.api import create_app
from nodemaster.cli import _copyable_address, _emit_output, run_cli, validate_base_url
from nodemaster.config import Settings
from nodemaster.nodes import parse_one
from nodemaster.store import Store, classify_failure_tier


def _wait_task(client: TestClient, task_id: int) -> dict:
    for _ in range(200):
        task = client.get(f"/api/tasks/{task_id}").raise_for_status().json()
        if task["state"] in {"completed", "failed", "cancelled"}:
            return task
        import time
        time.sleep(0.01)
    raise AssertionError(f"task {task_id} did not finish")


def test_restore_purge_and_fk_order_with_backup(tmp_path):
    app = create_app(tmp_path)
    store: Store = app.state.store
    src_id = store.add_source("s1", "nodes", "txt", "https://example.com/turn.txt", 32)
    cdn_id = store.import_nodes([parse_one("1.1.1.1:443", "cdn")])["ids"][0]
    turn_id = store.import_nodes([parse_one("turn://192.0.2.10:3478", "nodes")], src_id)["ids"][0]
    turn_auth_id = store.import_nodes([parse_one("turn://alice:secret@192.0.2.11:3478", "nodes")], src_id)["ids"][0]

    # Verify has_auth flag persisted safely (boolean only, never leaks credentials)
    listed = {row["id"]: row for row in store.list_nodes({}, -1)["items"]}
    assert listed[turn_id]["has_auth"] is False
    assert listed[turn_auth_id]["has_auth"] is True
    assert "secret" not in json.dumps(listed[turn_auth_id])

    # Create result + recommendation rows referencing turn_id (all FKs to nodes(id))
    tid = store.create_task("detect", {})
    rid = store.save_results_batch([(turn_id, tid, {
        "scope": "turn:test", "level": "full", "status": "passed",
        "latency": 50.0, "speed": None, "jitter": 1.0, "success_rate": 100.0, "score": 90.0,
        "data": {"target": {"relay_mode": "tcp"}, "samples": [{"success": True, "auth": "not_required"}]},
    })])[0]
    store.finish_task(tid, "completed", {
        "results": [],
        "recommendation_scopes": ["turn:test"],
        "recommendations": [{"scope": "turn:test", "node_id": turn_id, "result_id": rid, "rank": 1}],
    })

    # Soft-delete turn_id and cdn_id, plus mark turn_auth_id eliminated in node_sources
    store.node_action([turn_id, cdn_id], "delete", [])
    with store.connect(write=True) as db:
        db.execute("UPDATE node_sources SET eliminated=1 WHERE node_id=? AND source_id=?", (turn_auth_id, src_id))

    with TestClient(app) as client:
        st = client.get("/api/maintenance/status").raise_for_status().json()
        assert st["deleted_total"] == 2 and st["deleted_cdn"] == 1 and st["deleted_turn"] == 1
        assert st["eliminated_count"] == 1

        # Purge requires confirm=true
        assert client.post("/api/nodes/purge", json={"workspace": "turn"}).status_code == 422

        # Purge ONLY deleted TURN nodes (with FK rows in recommendations, node_sources, results)
        purged = client.post("/api/nodes/purge", json={
            "workspace": "turn", "clear_eliminated": True, "confirm": True,
        }).raise_for_status().json()
        assert purged["purged"] == 1
        assert purged["recommendations_deleted"] == 1
        assert purged["sources_unlinked"] == 1
        assert purged["results_deleted"] == 1
        assert purged["eliminated_cleared"] == 1
        assert list((tmp_path / "backups").glob("*.sqlite3"))
        assert store.get_node(turn_id, include_deleted=True) is None
        assert store.get_node(cdn_id, include_deleted=True) is not None  # CDN untouched

        # Restore deleted CDN node
        restored = client.post("/api/nodes/restore", json={"workspace": "cdn"}).raise_for_status().json()
        assert restored["restored"] == 1
        assert store.get_node(cdn_id) is not None


def test_source_refresh_restore_deleted_reactivates_deleted_and_eliminated(tmp_path, monkeypatch):
    payload = "turn://192.0.2.21:3478\nturn://192.0.2.22:3478\n"

    async def fake_download(client, url, timeout):
        return payload

    monkeypatch.setattr("nodemaster.sources.public_get", fake_download)
    app = create_app(tmp_path)
    store: Store = app.state.store
    with TestClient(app) as client:
        src = client.post("/api/sources", json={
            "name": "turn-csv", "kind": "nodes", "format": "auto", "content": "https://example.com/list.txt",
        }).raise_for_status().json()
        sid = src["id"]
        t1 = _wait_task(client, client.post(f"/api/sources/{sid}/refresh").json()["task_id"])
        assert t1["report"]["details"][0]["added"] == 2
        ids = [r["id"] for r in client.get("/api/nodes?workspace=turn").json()["items"]]
        store.node_action([ids[0]], "delete", [])
        with store.connect(write=True) as db:
            db.execute("UPDATE node_sources SET eliminated=1, present=0 WHERE node_id=? AND source_id=?", (ids[1], sid))

        # Default refresh skips both deleted and eliminated
        t2 = _wait_task(client, client.post(f"/api/sources/{sid}/refresh").json()["task_id"])
        assert t2["report"]["details"][0]["excluded"] == 2

        # Force refresh with restore_deleted=true reactivates both & clears eliminated=0
        t3 = _wait_task(client, client.post(f"/api/sources/{sid}/refresh?restore_deleted=true").json()["task_id"])
        det = t3["report"]["details"][0]
        assert det["restored"] == 2 and det["excluded"] == 0
        with store.connect() as db:
            elim = db.execute("SELECT count(*) FROM node_sources WHERE source_id=? AND eliminated=1", (sid,)).fetchone()[0]
        assert elim == 0
        assert client.get("/api/nodes?workspace=turn").json()["total"] == 2

        # Reset source eliminated endpoint
        with store.connect(write=True) as db:
            db.execute("UPDATE node_sources SET eliminated=1 WHERE source_id=?", (sid,))
        clr = client.post(f"/api/sources/{sid}/reset-eliminated").raise_for_status().json()
        assert clr["eliminated_cleared"] == 2


def test_scheme_a_lifecycle_tiers_dedup_cooldown_quarantine_and_recovery(tmp_path):
    assert classify_failure_tier("failed", {"samples": [{"error": "udp_proxy_required"}]}) == ("env", 0)
    assert classify_failure_tier("failed", {"samples": [{"error": "relay_peer_dns_failed"}]}) == ("env", 0)
    assert classify_failure_tier("failed", {"samples": [{"error": "tcp_timeout"}]}) == ("transient", 1)
    assert classify_failure_tier("failed", {"samples": [{"error": "authentication"}]}) == ("hard", 2)
    assert classify_failure_tier("passed", {"samples": [{"success": True}]}) == ("passed", 0)

    mode = {"status": "failed", "error": "udp_proxy_required"}
    seen: list[int] = []

    async def probe(node, settings, level):
        seen.append(node.id)
        if mode["status"] == "passed":
            return {
                "scope": "cdn:test", "level": "http", "status": "passed",
                "latency": 30.0, "speed": 10.0, "jitter": 1.0, "success_rate": 100.0, "score": 90.0,
                "data": {"samples": [{"success": True}]},
            }
        return {
            "scope": "cdn:test", "level": "http", "status": "failed",
            "latency": None, "speed": None, "jitter": None, "success_rate": 0.0, "score": None,
            "data": {"samples": [{"success": False, "error": mode["error"]}]},
        }

    app = create_app(tmp_path, probe=probe)
    store: Store = app.state.store
    store.set_settings({"app": Settings(fail_cooldown_threshold=3, fail_quarantine_threshold=5, cooldown_base_hours=12).model_dump()})
    nid = store.import_nodes([parse_one("1.1.1.1:443", "cdn")])["ids"][0]

    def row():
        return store.list_nodes({"ids": [nid]}, 1)["items"][0]

    def age_last_fail(hours: float = 2.0):
        old = (datetime.now(UTC) - timedelta(hours=hours)).isoformat(timespec="milliseconds")
        with store.connect(write=True) as db:
            db.execute("UPDATE nodes SET last_fail_counted=? WHERE id=?", (old, nid))

    with TestClient(app) as client:
        # 1. Environment error never increments fail_streak
        _wait_task(client, client.post("/api/tasks", json={"kind": "detect"}).json()["task_id"])
        assert row()["fail_streak"] == 0 and row()["lifecycle"] == "active"

        # 2. Hard failure adds weight 2; repeat within 1h is deduplicated
        mode.update(status="failed", error="tls_certificate")
        _wait_task(client, client.post("/api/tasks", json={"kind": "detect"}).json()["task_id"])
        assert row()["fail_streak"] == 2 and row()["lifecycle"] == "active"
        _wait_task(client, client.post("/api/tasks", json={"kind": "detect"}).json()["task_id"])
        assert row()["fail_streak"] == 2  # deduped within 1 hour!

        # 3. After >1h, transient failure (+1 -> 3) triggers cooldown (12h)
        age_last_fail(2.0)
        mode.update(status="failed", error="tcp_timeout")
        _wait_task(client, client.post("/api/tasks", json={"kind": "detect"}).json()["task_id"])
        r = row()
        assert r["fail_streak"] == 3 and r["lifecycle"] == "cooldown" and r["cooldown_until"] is not None

        # 4. Routine bulk detect skips cooling node (reports cooldown_skipped=1)
        seen.clear()
        skipped_task = _wait_task(client, client.post("/api/tasks", json={"kind": "detect"}).json()["task_id"])
        assert seen == [] and skipped_task["report"].get("cooldown_skipped") == 1

        # 5. Rule 1: only_expired=False (--all-items) penetrates cooldown; hard fail (+2 -> 5) quarantines (NOT soft-deleted!)
        age_last_fail(2.0)
        mode.update(status="failed", error="authentication")
        _wait_task(client, client.post("/api/tasks", json={"kind": "detect", "only_expired": False}).json()["task_id"])
        assert seen == [nid]
        r = row()
        assert r["lifecycle"] == "quarantined" and r["enabled"] == 0 and store.get_node(nid) is not None

        # 6. Rule 1 + Rule 2: targeted manual ids=[nid] probes quarantined node; on pass, resets streak & auto-enables!
        seen.clear()
        mode.update(status="passed", error="")
        _wait_task(client, client.post("/api/tasks", json={"kind": "detect", "ids": [nid]}).json()["task_id"])
        assert seen == [nid]
        r = row()
        assert r["lifecycle"] == "active" and r["fail_streak"] == 0 and r["cooldown_until"] is None and r["enabled"] == 1


def test_retain_nodes_defaults_to_disable_and_watch_skips_env_errors(tmp_path, monkeypatch):
    files = {"https://list.example/a.txt": "192.0.2.1\n192.0.2.2\n"}

    async def download(client, url, timeout):
        return files[url]

    async def probe(node, settings, level):
        if node.host == "192.0.2.1":
            return {
                "scope": "cdn:t", "level": "http", "status": "failed",
                "latency": None, "speed": None, "jitter": None, "success_rate": 0.0, "score": None,
                "data": {"samples": [{"success": False, "error": "proxy_connect_failed"}]},
            }
        return {
            "scope": "cdn:t", "level": "http", "status": "passed",
            "latency": 40.0, "speed": 10.0, "jitter": 1.0, "success_rate": 100.0, "score": 85.0,
            "data": {"samples": [{"success": True}]},
        }

    monkeypatch.setattr("nodemaster.sources.public_get", download)
    app = create_app(tmp_path, probe=probe)
    with TestClient(app) as client:
        batch = client.post("/api/sources/batch", json={"urls": "https://list.example/a.txt", "kind": "cdn"}).json()
        _wait_task(client, batch["task_id"])
        _wait_task(client, client.post("/api/tasks", json={"kind": "detect"}).json()["task_id"])

        # Default retain_nodes mode is "disable" (does NOT soft-delete)
        prev = client.post("/api/nodes/retain", json={"filters": {"status": ["passed"]}}).raise_for_status().json()
        assert prev["mode"] == "disable" and prev["kept"] == 1 and prev["removed"] == 1
        # Cross-mode token replay must be rejected (409)
        assert client.post("/api/nodes/retain", json={
            "filters": {"status": ["passed"]}, "token": prev["token"], "mode": "delete",
        }).status_code == 409
        applied = client.post("/api/nodes/retain", json={
            "filters": {"status": ["passed"]}, "token": prev["token"],
        }).raise_for_status().json()
        assert applied["removed"] == 1
        st = client.get("/api/maintenance/status").json()
        assert st["deleted_total"] == 0  # only disabled, NOT soft-deleted
        assert client.get("/api/nodes").json()["total"] == 2

        # Watch must NOT eliminate nodes whose failure tier is "env"
        sid = client.get("/api/sources").json()[0]["id"]
        files["https://list.example/a.txt"] = "192.0.2.1\n192.0.2.2\n192.0.2.3\n"
        # Re-enable 192.0.2.1 so watch tests it
        nid1 = next(r["id"] for r in client.get("/api/nodes").json()["items"] if r["host"] == "192.0.2.1")
        client.post("/api/nodes/actions", json={"ids": [nid1], "action": "enable"}).raise_for_status()
        w = _wait_task(client, client.post("/api/tasks", json={
            "kind": "watch", "sources": [sid], "eliminate": 1,
        }).json()["task_id"])
        with app.state.store.connect() as db:
            elim_ids = [r[0] for r in db.execute("SELECT node_id FROM node_sources WHERE source_id=? AND eliminated=1", (sid,))]
        assert nid1 not in elim_ids  # env error protected!
        assert w["state"] == "completed"


def test_cli_five_edge_cases_and_maintain_actions(tmp_path, capsys):
    # 1. IPv6 already bracketed + validate_base_url invalid port
    assert _copyable_address({"host": "[2606:4700::1]", "port": 443, "protocol": "cdn"}) == "[2606:4700::1]:443"
    assert _copyable_address({"host": "2606:4700::1", "port": 443, "protocol": "cdn"}) == "[2606:4700::1]:443"
    for bad in ("http://127.0.0.1:abc", "http://127.0.0.1:99999", "http://127.0.0.1:0", "http://127.0.0.1:8765#frag"):
        with pytest.raises(Exception):
            validate_base_url(bad)
    assert run_cli(["--base-url", "http://127.0.0.1:abc", "status"]) == 2
    capsys.readouterr()

    # 2. Empty _emit_output writes 0 bytes to BOTH file and stdout
    empty_file = tmp_path / "empty.txt"
    _emit_output("", str(empty_file))
    assert empty_file.read_bytes() == b""
    _emit_output("", None)
    assert capsys.readouterr().out == ""

    # 3. ReadTimeout (exit 3) vs ConnectError (exit 2) vs 200 non-JSON (exit 1)
    def timeout_handler(req):
        raise httpx.ReadTimeout("slow cleanup", request=req)

    def connect_handler(req):
        raise httpx.ConnectError("refused", request=req)

    def html_handler(req):
        return httpx.Response(200, text="<html>not json</html>", headers={"content-type": "text/html"})

    with httpx.Client(transport=httpx.MockTransport(timeout_handler), base_url="http://127.0.0.1:8765") as c:
        assert run_cli(["status"], client=c) == 3
        assert "--http-timeout" in capsys.readouterr().err
    with httpx.Client(transport=httpx.MockTransport(connect_handler), base_url="http://127.0.0.1:8765") as c:
        assert run_cli(["status"], client=c) == 2
        assert "无法连接" in capsys.readouterr().err
    with httpx.Client(transport=httpx.MockTransport(html_handler), base_url="http://127.0.0.1:8765") as c:
        assert run_cli(["status"], client=c) == 1
        assert "非 JSON" in capsys.readouterr().err

    # 4. GBK CSV import auto-fallback, undecodable error, restored/excluded print, export conflict, maintain
    gbk_csv = tmp_path / "gbk.csv"
    gbk_csv.write_bytes("IP 地址,端口,备注\r\n1.1.1.1,443,香港优选\r\n".encode("gbk"))
    bad_bin = tmp_path / "bad.txt"
    bad_bin.write_bytes(b"\xff\xfe\x80\x81")

    app = create_app(tmp_path)
    with TestClient(app) as tc:
        assert run_cli(["import", "--file", str(gbk_csv), "--kind", "cdn"], client=tc) == 0
        out = capsys.readouterr().out
        assert "added=1" in out and "restored=0" in out and "excluded=0" in out

        assert run_cli(["import", "--file", str(bad_bin), "--encoding", "utf-8", "--kind", "cdn"], client=tc) == 1
        assert "无法按 utf-8 解码" in capsys.readouterr().err

        # Export conflict: --group with --workspace or --status rejected with exit code 2
        assert run_cli(["export", "--group", "cdn", "--workspace", "cdn"], client=tc) == 2
        assert "不能与" in capsys.readouterr().err
        assert run_cli(["export", "--group", "cdn", "--status", "passed"], client=tc) == 2
        capsys.readouterr()

        # Soft-delete and exercise maintain --purge-deleted guard + --restore-deleted
        nid = app.state.store.list_nodes({}, 1)["items"][0]["id"]
        app.state.store.node_action([nid], "delete", [])
        assert run_cli(["maintain", "--purge-deleted"], client=tc) == 2  # missing --confirm
        capsys.readouterr()
        assert run_cli(["maintain", "--restore-deleted", "--workspace", "cdn"], client=tc) == 0
        assert "restored=1" in capsys.readouterr().out
        app.state.store.node_action([nid], "delete", [])
        assert run_cli(["maintain", "--purge-deleted", "--workspace", "cdn", "--confirm"], client=tc) == 0
        assert "purged=1" in capsys.readouterr().out


async def test_cancel_queued_task_and_reenqueue_does_not_crash_worker(tmp_path):
    """Regression H2: cancelling a queued task then re-enqueueing same payload must not KeyError the worker."""
    import asyncio
    from nodemaster.jobs import TaskManager

    store = Store(tmp_path)
    store.initialize()
    ids = store.import_nodes([parse_one("192.0.2.10", "cdn"), parse_one("192.0.2.11", "cdn")])["ids"]
    gate = asyncio.Event()

    async def slow_probe(node, settings, level):
        if node.id == ids[0]:
            await gate.wait()
        return {"scope": "cdn:test", "level": "http", "status": "passed", "latency": 10.0,
                "speed": 5.0, "jitter": 0.0, "success_rate": 100.0, "score": 90.0, "data": {"samples": []}}

    manager = await TaskManager(store, probe=slow_probe).start()
    try:
        t1 = await manager.enqueue("detect", {"ids": [ids[0], ids[1]], "group": "cdn", "level": "standard"})
        t2 = await manager.enqueue("detect", {"ids": [ids[1], ids[0]], "group": "cdn", "level": "standard"})
        assert await manager.cancel(t2) is True
        # Re-enqueue identical payload while t2 is still sitting in heavy_queue
        t3 = await manager.enqueue("detect", {"ids": [ids[1], ids[0]], "group": "cdn", "level": "standard"})
        assert t3 != t2
        gate.set()
        for _ in range(200):
            row = store.task(t3)
            if row and row["state"] == "completed":
                break
            await asyncio.sleep(0.01)
        assert store.task(t1)["state"] == "completed"
        assert store.task(t2)["state"] == "cancelled"
        assert store.task(t3)["state"] == "completed"
        assert not manager.worker.done()
    finally:
        await manager.close()


def test_hidden_bugs_purge_guard_tiers_region_latency_and_cli_none(tmp_path, capsys):
    # M4: TURN rejections produce status="partial" (endpoint_reachable=True, 0 passed) -> must still score hard (2)
    assert classify_failure_tier("partial", {"samples": [{"error": "authentication"}]}) == ("hard", 2)
    assert classify_failure_tier("partial", {"samples": [{"error": "tcp_relay_unsupported"}]}) == ("hard", 2)
    assert classify_failure_tier("partial", {"samples": [{"error": "http_timeout"}]}) == ("transient", 1)

    # Codex NB1/NB2: malformed URL & non-finite --http-timeout return exit 2 cleanly (no traceback)
    assert run_cli(["--base-url", "http://[::1", "status"]) == 2
    assert run_cli(["--http-timeout", "nan", "status"]) == 2
    assert run_cli(["--http-timeout", "inf", "status"]) == 2
    capsys.readouterr()

    app = create_app(tmp_path)
    store: Store = app.state.store
    with TestClient(app) as tc:
        # M9: `sources` command handles NULL status cleanly
        sid = store.add_source("fresh-src", "cdn", "txt", "https://example.com/list.txt", 10, enabled=True)
        assert run_cli(["sources"], client=tc) == 0
        assert "fresh-src" in capsys.readouterr().out

        # L24: PATCH /api/sources/{id} with empty body returns 422 (not 500)
        assert tc.patch(f"/api/sources/{sid}", json={}).status_code == 422

        # M14: purge_deleted_nodes(ids=..., clear_eliminated=True) scopes eliminated reset to ids
        nids = store.import_nodes([parse_one("192.0.2.21", "cdn"), parse_one("192.0.2.22", "cdn")], sid)["ids"]
        with store.connect(write=True) as db:
            db.execute("UPDATE node_sources SET eliminated=1 WHERE source_id=?", (sid,))
        assert store.purge_deleted_nodes(workspace="cdn", ids=[], clear_eliminated=True)["eliminated_cleared"] == 0
        res_scoped = store.purge_deleted_nodes(workspace="cdn", ids=[nids[0]], clear_eliminated=True)
        assert res_scoped["eliminated_cleared"] == 1
        with store.connect() as db:
            rem = [r[0] for r in db.execute("SELECT node_id FROM node_sources WHERE source_id=? AND eliminated=1", (sid,))]
        assert rem == [nids[1]]

        # H3: active task blocks POST /api/nodes/purge with HTTP 409, and save_results_batch ignores vanished node_id
        store.node_action([nids[0]], "delete", [])
        active_tid = store.create_task("detect", {"group": "cdn"})
        assert tc.post("/api/nodes/purge", json={"workspace": "cdn", "confirm": True}).status_code == 409
        saved = store.save_results_batch([
            (999999, active_tid, {"scope": "cdn:t", "level": "http", "status": "passed", "latency": 5.0, "data": {"samples": []}}),
            (nids[1], active_tid, {"scope": "cdn:t", "level": "http", "status": "passed", "latency": 250.0, "data": {"samples": []}}),
        ])
        assert saved[0] is None and isinstance(saved[1], int)
        # M6: blank/comma region_latency_limits and non-CDN rows still obey max_latency
        turn_id = store.import_nodes([parse_one("turn://198.51.100.22:3478")])["ids"][0]
        store.save_results_batch([
            (turn_id, active_tid, {"scope": "turn:t", "level": "full", "status": "passed", "latency": 250.0, "data": {"samples": []}}),
        ])
        store.finish_task(active_tid, "completed", {
            "recommendations": [
                {"scope": "cdn:t", "node_id": 999999, "result_id": 999999, "rank": 1},
            ],
            "recommendation_scopes": ["cdn:t"],
        }, progress={"total": 2, "done": 2, "succeeded": 1, "failed": 1})
        assert store.task(active_tid)["done"] == 2
        assert store.list_nodes({"max_latency": 100, "region_latency_limits": ","}, -1)["total"] == 0
        assert store.list_nodes({"workspace": "turn", "max_latency": 100, "region_latency_limits": "HK:300"}, -1)["total"] == 0
        # Now that task completed, purge succeeds cleanly
        assert tc.post("/api/nodes/purge", json={"workspace": "cdn", "confirm": True}).status_code == 200
