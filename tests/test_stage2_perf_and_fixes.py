import asyncio
import os
import shutil
import socket
import sqlite3
import struct
from pathlib import Path

import httpx
import pytest
from aioice import stun
from cryptography.fernet import Fernet
from fastapi.testclient import TestClient

from nodemaster.api import create_app
from nodemaster.config import Settings, resolve_data_dir
from nodemaster.db import SCHEMA
from nodemaster.jobs import TaskManager
from nodemaster.nodes import parse_one
from nodemaster.offline_geo import COUNTRY_FILENAME, OfflineGeoDatabase
from nodemaster.probes import cached_getaddrinfo, clear_dns_cache, turn_sample
from nodemaster.quality import QualityService
from nodemaster.store import Store

FIXTURES = Path(__file__).parent / "fixtures" / "offline_geo"


def _save_cdn(store: Store, host: str, *, latency: float | None, speed: float | None, score: float | None,
              country: str | None = None, proxy_suspected: bool = False, status: str = "passed") -> int:
    nid = store.import_nodes([parse_one(host, "cdn")])["ids"][0]
    tid = store.create_task("detect", {})
    sample = {"resolved_ip": host, "success": status == "passed"}
    if proxy_suspected:
        sample.update({"tcp_ms": 1.2, "tls_ms": 88.0, "proxy_suspected": True})
    else:
        sample.update({"tcp_ms": 25.0, "tls_ms": 40.0})
    store.save_result(nid, tid, {
        "scope": "cdn:test", "level": "http", "status": status,
        "latency": latency, "speed": speed, "success_rate": 100 if status == "passed" else 0,
        "jitter": 1.0, "score": score, "data": {"samples": [sample]},
    })
    store.finish_task(tid, "completed", {})
    if country:
        store.save_quality(host, "dbip", "passed", {"country": country}, {})
    return nid


def test_p01_p02_v8_to_v9_migration_backfills_locations_proxy_suspected_and_relay_mode(tmp_path):
    store = Store(tmp_path)
    (tmp_path / "local.key").write_bytes(Fernet.generate_key())
    with sqlite3.connect(store.path) as db:
        for idx, sql in enumerate(SCHEMA[:8], 1):
            for stmt in sql.split(";"):
                if stmt.strip():
                    db.execute(stmt)
            db.execute(f"PRAGMA user_version={idx}")
        db.executescript("""
          INSERT INTO nodes(id,fingerprint,name,protocol,host,port,transport,secret,notes,tags,created,enabled,deleted,latest_id)
            VALUES (1,'fp1','cdn1','cdn','192.0.2.1',443,'tcp',X'00','','[]','2026-11-01',1,NULL,10),
                   (2,'fp2','turn1','turn','192.0.2.2',3478,'tcp',X'00','','[]','2026-11-01',1,NULL,11);
          INSERT INTO tasks(id,kind,state,options,created) VALUES (1,'detect','completed','{}','2026-11-01');
          INSERT INTO results(id,node_id,task_id,scope,level,status,latency,score,data,tested,endpoint_ip)
            VALUES (10,1,1,'cdn:s','http','passed',40,85,'{"samples":[{"success":true,"tcp_ms":1.1,"tls_ms":95.0,"resolved_ip":"192.0.2.1"}]}','2026-11-01','192.0.2.1'),
                   (11,2,1,'turn:s','full','passed',60,90,'{"target":{"relay_mode":"tcp"},"samples":[{"success":true,"resolved_ip":"192.0.2.2"}]}','2026-11-01','192.0.2.2');
          INSERT INTO quality_checks(ip,provider,checked,status,data,raw) VALUES
            ('192.0.2.1','dbip','2026-11-01','passed','{"country":"US","city":"Dallas"}','{}'),
            ('192.0.2.1','offline','2026-11-01','passed','{"country":"SG"}','{}'),
            ('192.0.2.2','ipinfo','2026-11-01','passed','{"country":"JP","city":"Tokyo"}','{}');
        """)
    store.initialize()
    with store.connect() as db:
        assert db.execute("PRAGMA user_version").fetchone()[0] == len(SCHEMA)
        assert db.execute("SELECT proxy_suspected FROM results WHERE id=10").fetchone()[0] == 1
        assert db.execute("SELECT relay_mode FROM results WHERE id=11").fetchone()[0] == "tcp"
        loc1 = db.execute("SELECT provider, country_code FROM ip_locations WHERE ip='192.0.2.1'").fetchone()
        assert (loc1["provider"], loc1["country_code"]) == ("offline", "SG")
        loc2 = db.execute("SELECT provider, country_code FROM ip_locations WHERE ip='192.0.2.2'").fetchone()
        assert (loc2["provider"], loc2["country_code"]) == ("ipinfo", "JP")
    summary = store.summary()
    assert summary["network_status"]["suspected_tun_count"] == 1
    listing = store.list_nodes({"workspace": "all"}, 10)
    assert listing["total"] == 2
    assert all("last_available" not in row for row in listing["items"])
    by_id = {row["id"]: row for row in listing["items"]}
    assert by_id[1]["location"]["country"] == "SG"
    assert by_id[2]["relay_mode"] == "tcp"


def test_b06_per_region_limit_respects_explicit_sort_and_keeps_default_fallback(tmp_path):
    store = Store(tmp_path)
    store.initialize()
    id_high_score = _save_cdn(store, "192.0.2.1", latency=120, speed=5, score=95, country="HK")
    id_fast_speed = _save_cdn(store, "192.0.2.2", latency=140, speed=80, score=70, country="HK")
    id_low_lat = _save_cdn(store, "192.0.2.3", latency=25, speed=10, score=60, country="HK")
    id_null_speed = _save_cdn(store, "192.0.2.4", latency=50, speed=None, score=99, country="HK")

    by_speed = store.list_nodes({"workspace": "cdn", "per_region_limit": 1, "sort": "speed", "ascending": False})["items"]
    assert [r["id"] for r in by_speed] == [id_fast_speed]

    by_lat = store.list_nodes({"workspace": "cdn", "per_region_limit": 1, "sort": "latency", "ascending": True})["items"]
    assert [r["id"] for r in by_lat] == [id_low_lat]

    by_default = store.list_nodes({"workspace": "cdn", "per_region_limit": 1})["items"]
    assert [r["id"] for r in by_default] == [id_null_speed]

    by_score_asc = store.list_nodes({"workspace": "cdn", "per_region_limit": 1, "sort": "score", "ascending": True})["items"]
    assert [r["id"] for r in by_score_asc] == [id_low_lat]
    assert id_high_score != id_low_lat


def test_p03_ranked_nodes_cache_hits_and_invalidates_on_write(tmp_path, monkeypatch):
    app = create_app(tmp_path)
    with TestClient(app) as client:
        store = app.state.store
        _save_cdn(store, "192.0.2.1", latency=30, speed=20, score=90, country="HK")
        _save_cdn(store, "192.0.2.2", latency=60, speed=10, score=75, country="JP")

        list_calls = 0
        orig_list = store.list_nodes

        def counted_list(*args, **kwargs):
            nonlocal list_calls
            list_calls += 1
            return orig_list(*args, **kwargs)

        monkeypatch.setattr(store, "list_nodes", counted_list)
        r1 = client.get("/api/suggestions", params={"group": "cdn", "mode": "combined", "limit": 1, "offset": 0}).raise_for_status().json()
        r2 = client.get("/api/suggestions", params={"group": "cdn", "mode": "combined", "limit": 1, "offset": 1}).raise_for_status().json()
        assert list_calls == 1
        assert r1["total"] == r2["total"] == 2
        assert r1["items"][0]["id"] != r2["items"][0]["id"]

        # Any write bumps write_version and invalidates the cache immediately.
        _save_cdn(store, "192.0.2.3", latency=15, speed=50, score=99, country="SG")
        r3 = client.get("/api/suggestions", params={"group": "cdn", "mode": "combined", "limit": 1, "offset": 0}).raise_for_status().json()
        assert list_calls == 2
        assert r3["total"] == 3


def test_p06_settings_and_keys_cache_syncs_across_store_instances(tmp_path):
    s1 = Store(tmp_path)
    s1.initialize()
    s2 = Store(tmp_path)
    s2.initialize()
    assert s1.get_settings_model().top_n == 20
    s2.set_settings({"app": Settings(top_n=77).model_dump()}, {"ipinfo_key": "secret-token-1"})
    assert s1.get_settings_model().top_n == 77
    assert s1.get_provider_keys(("ipinfo", "abuseipdb"))["ipinfo"] == "secret-token-1"
    s2.set_settings({}, {"ipinfo_key": "secret-token-2"})
    assert s1.get_provider_keys(("ipinfo", "abuseipdb"))["ipinfo"] == "secret-token-2"


@pytest.mark.asyncio
async def test_p05_p06_p08_streaming_two_stage_single_tx_commit_and_proxy_suspected(tmp_path):
    store = Store(tmp_path)
    store.initialize()
    store.set_settings({"app": Settings(
        cdn_concurrency=4, download_concurrency=2, two_stage_speedtest=True
    ).model_dump()})
    ids = store.import_nodes([parse_one(f"192.0.2.{i}", "cdn") for i in range(1, 5)])["ids"]

    slow_preflight_started = asyncio.Event()
    download_started_before_slow_preflight_ended = asyncio.Event()
    slow_preflight_done = False

    async def probe(node, settings, level):
        nonlocal slow_preflight_done
        is_preflight = settings.download_bytes == 1
        if is_preflight and node.host == "192.0.2.4":
            slow_preflight_started.set()
            try:
                await asyncio.wait_for(download_started_before_slow_preflight_ended.wait(), timeout=2.0)
            finally:
                slow_preflight_done = True
            return {"scope": "cdn:s", "level": "http", "status": "failed", "latency": None,
                    "speed": None, "success_rate": 0, "jitter": None, "score": None,
                    "data": {"samples": [{"success": False, "error": "timeout"}]}}
        if not is_preflight:
            if not slow_preflight_done:
                download_started_before_slow_preflight_ended.set()
            suspected = node.host == "192.0.2.2"
            return {"scope": "cdn:s", "level": "http", "status": "passed", "latency": 12.0,
                    "speed": 25.0, "success_rate": 100, "jitter": 1.0, "score": 92.0,
                    "data": {"samples": [{"success": True, "resolved_ip": node.host,
                                          "tcp_ms": 1.1 if suspected else 20.0,
                                          "tls_ms": 90.0 if suspected else 30.0,
                                          "proxy_suspected": suspected}]}}
        # Fast preflight pass for nodes 1..3
        await slow_preflight_started.wait()
        return {"scope": "cdn:s", "level": "http", "status": "passed", "latency": 10.0,
                "speed": 1.0, "success_rate": 100, "jitter": 0.0, "score": 80.0,
                "data": {"samples": [{"success": True, "resolved_ip": node.host}]}}

    manager = await TaskManager(store, probe=probe).start()
    try:
        tid = await manager.enqueue("detect", {"group": "cdn", "ids": ids})
        for _ in range(100):
            task = store.task(tid)
            if task and task["state"] in {"completed", "failed", "cancelled"}:
                break
            await asyncio.sleep(0.05)
        assert task["state"] == "completed"
        assert download_started_before_slow_preflight_ended.is_set()
        assert (task["succeeded"], task["failed"]) == (3, 1)
        by_host = {row["host"]: row for row in task["report"]["results"]}
        assert by_host["192.0.2.2"]["proxy_suspected"] is True
        assert by_host["192.0.2.3"]["proxy_suspected"] is False
        assert by_host["192.0.2.4"]["proxy_suspected"] is False
    finally:
        await manager.close()


@pytest.mark.asyncio
async def test_p05_continuous_pool_has_no_wave_barrier(tmp_path):
    store = Store(tmp_path)
    store.initialize()
    store.set_settings({"app": Settings(cdn_concurrency=2, two_stage_speedtest=False).model_dump()})
    ids = store.import_nodes([parse_one(f"192.0.2.{i}", "cdn") for i in range(1, 7)])["ids"]

    fast_finished = 0
    fast_all_done = asyncio.Event()

    async def probe(node, settings, level):
        nonlocal fast_finished
        if node.host == "192.0.2.6":
            # Stalled node should NOT block the other worker from completing all 5 fast nodes.
            await asyncio.wait_for(fast_all_done.wait(), timeout=2.0)
        else:
            fast_finished += 1
            if fast_finished == 5:
                fast_all_done.set()
        return {"scope": "cdn:s", "level": "http", "status": "passed", "latency": 10.0,
                "speed": 10.0, "success_rate": 100, "jitter": 0.0, "score": 85.0,
                "data": {"samples": [{"success": True, "resolved_ip": node.host}]}}

    manager = await TaskManager(store, probe=probe).start()
    try:
        tid = await manager.enqueue("detect", {"group": "cdn", "ids": ids})
        for _ in range(100):
            task = store.task(tid)
            if task and task["state"] == "completed":
                break
            await asyncio.sleep(0.05)
        assert task["state"] == "completed"
        assert fast_all_done.is_set()
        assert task["succeeded"] == 6
    finally:
        await manager.close()


@pytest.mark.asyncio
async def test_b07_p07_mmdb_version_invalidation_lru_and_negative_cache(tmp_path):
    store = Store(tmp_path)
    store.initialize()
    geo = tmp_path / "geo"
    geo.mkdir()
    mmdb_dest = geo / COUNTRY_FILENAME
    shutil.copyfile(FIXTURES / "GeoIP2-Country-Test.mmdb", mmdb_dest)

    # 1. Seed a stale offline row with an older mmdb_version for both a present IP and a dropped IP.
    store.save_quality("81.2.69.160", "offline", "passed", {"country": "ZZ", "mmdb_version": "old-v1"}, {})
    store.save_quality("1.1.1.1", "offline", "passed", {"country": "ZZ", "mmdb_version": "old-v1"}, {})
    store.save_quality("1.1.1.1", "dbip", "passed", {"country": "AU"}, {})

    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda req: httpx.Response(500))) as client:
        svc = QualityService(store, Settings(quality_dbip_enabled=False), client)
        # First check refreshes stale offline row immediately due to mmdb_version mismatch.
        r_hit = await svc.check("81.2.69.160")
        assert r_hit["profile"]["location"]["country"] == "GB"
        # LRU cache hit works synchronously without touching MMDB reader.
        hit, val = svc.offline_geo.lookup_cached("81.2.69.160")
        assert hit is True and val["country"] == "GB"
        # Dropped IP clears stale offline row so online dbip AU takes over!
        await svc.check("1.1.1.1")
        node_id = store.import_nodes([parse_one("1.1.1.1", "cdn")])["ids"][0]
        row = store.list_nodes({"ids": [node_id]})["items"][0]
        assert row["location"]["country"] == "AU"
        assert row["location"]["provider"] == "dbip"

    # 2. Negative cache for provider_auth (401) suppresses repeats until API key changes, and http_error suppresses short-TTL retries.
    auth_calls = 0
    err_calls = 0

    def handler(request: httpx.Request):
        nonlocal auth_calls, err_calls
        if "ipinfo.io" in str(request.url):
            auth_calls += 1
            if request.headers.get("Authorization") == "Bearer bad-key":
                return httpx.Response(401)
            return httpx.Response(200, json={"ip": "8.8.8.8", "country": "US"})
        err_calls += 1
        return httpx.Response(503)

    store.set_settings({}, {"ipinfo_key": "bad-key"})
    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        svc = QualityService(store, Settings(quality_dbip_enabled=True, quality_location_fallback=False, quality_interval_seconds=1.0), client)
        svc.next_request = {k: 0.0 for k in svc.next_request}
        r1 = await svc.check("8.8.8.8")
        assert r1["providers"]["ipinfo"] == "provider_auth"
        assert r1["providers"]["dbip"] == "http_error"
        assert (auth_calls, err_calls) == (1, 1)

        # Second automatic check with same bad key and within 5-min http_error TTL makes 0 upstream calls.
        r2 = await svc.check("8.8.8.8")
        assert r2["providers"]["ipinfo"] == "provider_auth"
        assert r2["providers"]["dbip"] == "http_error"
        assert (auth_calls, err_calls) == (1, 1)

        # Changing the key immediately clears auth backoff and succeeds.
        svc.keys["ipinfo"] = "good-key"
        svc.next_request["ipinfo"] = 0.0
        r3 = await svc.check("8.8.8.8")
        assert r3["providers"]["ipinfo"] == "passed"
        assert auth_calls == 2


@pytest.mark.asyncio
async def test_p07_dns_cache_deduplicates_and_preserves_port(monkeypatch):
    clear_dns_cache()
    loop = asyncio.get_running_loop()
    calls = 0

    async def fake_getaddrinfo(host, port, *, family=0, type=0, proto=0, flags=0):
        nonlocal calls
        calls += 1
        await asyncio.sleep(0.02)
        return [(socket.AF_INET, type or socket.SOCK_STREAM, 0, "", ("198.51.100.42", port))]

    monkeypatch.setattr(loop, "getaddrinfo", fake_getaddrinfo)
    a, b = await asyncio.gather(
        cached_getaddrinfo("cache.example.test", 3478),
        cached_getaddrinfo("cache.example.test", 5349),
    )
    assert calls == 1
    assert a == [(socket.AF_INET, ("198.51.100.42", 3478))]
    assert b == [(socket.AF_INET, ("198.51.100.42", 5349))]
    c = await cached_getaddrinfo("cache.example.test", 8443)
    assert calls == 1
    assert c == [(socket.AF_INET, ("198.51.100.42", 8443))]
    clear_dns_cache()


def test_b08_resolve_data_dir_is_cwd_independent(tmp_path, monkeypatch):
    monkeypatch.setenv("NODEMASTER_DATA_DIR", "custom_rel_dir")
    p_from_repo = resolve_data_dir()
    monkeypatch.chdir(tmp_path)
    p_from_other_cwd = resolve_data_dir()
    assert p_from_repo == p_from_other_cwd
    assert p_from_repo.name == "custom_rel_dir"


@pytest.mark.asyncio
async def test_b08_turn_quick_tcp_routes_via_http_connect_proxy_when_direct_probe_false(monkeypatch):
    clear_dns_cache()
    for key in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "NO_PROXY"):
        monkeypatch.delenv(key, raising=False)
        monkeypatch.delenv(key.lower(), raising=False)
    monkeypatch.setenv("NO_PROXY", "127.0.0.1,localhost")

    connect_targets: list[bytes] = []

    async def proxy_handler(reader: asyncio.StreamReader, writer: asyncio.StreamWriter):
        try:
            head = await reader.readuntil(b"\r\n\r\n")
            connect_targets.append(head.splitlines()[0])
            writer.write(b"HTTP/1.1 200 Connection established\r\n\r\n")
            await writer.drain()
            # Read STUN BINDING request over TCP and return valid STUN BINDING response.
            hdr = await reader.readexactly(20)
            _, length = struct.unpack("!HH", hdr[:4])
            body = await reader.readexactly(length) if length else b""
            req = stun.parse_message(hdr + body)
            resp = stun.Message(
                message_method=stun.Method.BINDING,
                message_class=stun.Class.RESPONSE,
                transaction_id=req.transaction_id,
            )
            resp.attributes["XOR-MAPPED-ADDRESS"] = ("203.0.113.5", 43210)
            writer.write(bytes(resp))
            await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()

    async with asyncio.timeout(5):
        async with await asyncio.start_server(proxy_handler, "127.0.0.1", 0) as proxy_srv:
            proxy_port = proxy_srv.sockets[0].getsockname()[1]
            monkeypatch.setenv("HTTP_PROXY", f"http://127.0.0.1:{proxy_port}")
            node = parse_one("turn://198.51.100.77:3478?transport=tcp")
            row: dict = {}
            ok = await turn_sample(node, Settings(cdn_direct_probe=False, connect_timeout=2, request_timeout=2), "quick", row, 0, None)
    assert ok is True, row
    assert row.get("binding_ok") is True
    assert row.get("mapped_address") == ["203.0.113.5", 43210]
    assert connect_targets == [b"CONNECT 198.51.100.77:3478 HTTP/1.1"]


def test_p09_resolve_endpoints_api_batch_and_restore_deleted(tmp_path):
    with TestClient(create_app(tmp_path)) as client:
        resp = client.post("/api/nodes/resolve-endpoints", json={
            "items": [
                {"content": "1.1.1.1:443", "kind": "cdn"},
                {"content": "turn://user:pass@198.51.100.9:3478?transport=tcp", "kind": "nodes"},
                {"content": "1.1.1.1:443", "kind": "cdn"},
            ],
            "restore_deleted": True,
        }).raise_for_status().json()
        ids = resp["ids"]
        assert len(ids) == 3
        assert ids[0] == ids[2] and ids[0] != ids[1]
        # No et-active tag pollution and no import audit spam.
        node = client.get(f"/api/nodes/{ids[0]}").raise_for_status().json()
        assert node["tags"] == []

        # Soft-delete node 0, then verify restore_deleted=False returns None while restore_deleted=True revives it.
        client.post("/api/nodes/actions", json={"ids": [ids[0]], "action": "delete", "confirm": True}).raise_for_status()
        r_no_restore = client.post("/api/nodes/resolve-endpoints", json={
            "items": [{"content": "1.1.1.1:443", "kind": "cdn"}, {"content": "turn://user:pass@198.51.100.9:3478?transport=tcp", "kind": "nodes"}],
            "restore_deleted": False,
        }).raise_for_status().json()
        assert r_no_restore["ids"] == [None, ids[1]]

        r_restore = client.post("/api/nodes/resolve-endpoints", json={
            "items": [{"content": "1.1.1.1:443", "kind": "cdn"}],
            "restore_deleted": True,
        }).raise_for_status().json()
        assert r_restore["ids"] == [ids[0]]


def test_b_s2_01_and_06_backfill_offline_survives_close_and_uses_index(tmp_path, monkeypatch):
    store = Store(tmp_path)
    store.initialize()
    geo = tmp_path / "geo"
    geo.mkdir()
    shutil.copyfile(FIXTURES / "GeoIP2-Country-Test.mmdb", geo / COUNTRY_FILENAME)

    # B-S2-01: close_offline_geo() racing mid-backfill must not cause AttributeError.
    orig_connect = store.connect
    closed_once = False

    def racing_connect(*args, **kwargs):
        nonlocal closed_once
        if not closed_once and not kwargs.get("write"):
            closed_once = True
            store.close_offline_geo()
        return orig_connect(*args, **kwargs)

    monkeypatch.setattr(store, "connect", racing_connect)
    written = store._backfill_offline_locations(["81.2.69.160"])
    assert written == 1
    assert closed_once is True

    # B-S2-06: verify EXPLAIN QUERY PLAN uses quality_ip index search, not a full quality_checks scan.
    monkeypatch.setattr(store, "connect", orig_connect)
    with store.connect() as db:
        plan = [
            row["detail"] for row in db.execute(
                """EXPLAIN QUERY PLAN
                   SELECT ip, json_extract(data, '$.mmdb_version') AS mv FROM quality_checks
                   WHERE id IN (
                       SELECT MAX(id) FROM quality_checks
                       WHERE provider='offline' AND status='passed'
                         AND ip IN (SELECT value FROM json_each(?))
                       GROUP BY ip
                   ) AND checked>=?""",
                ('["81.2.69.160"]', "2020-01-01"),
            )
        ]
    assert any("USING INDEX quality_ip" in step for step in plan), plan
    assert not any("SCAN quality_checks" in step for step in plan), plan


@pytest.mark.asyncio
async def test_b_s2_02_quality_inflight_cancel_does_not_leak_to_subsequent_caller(tmp_path):
    store = Store(tmp_path)
    store.initialize()
    store.set_settings({}, {"ipinfo_key": "tok"})

    first_started = asyncio.Event()
    allow_unwind = asyncio.Event()
    calls = 0

    async def slow_handler(request: httpx.Request):
        nonlocal calls
        calls += 1
        if calls == 1:
            first_started.set()
            try:
                await asyncio.sleep(5)
            except asyncio.CancelledError:
                await allow_unwind.wait()
                raise
        return httpx.Response(200, json={"ip": "8.8.8.8", "country": "US"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(slow_handler)) as client:
        svc = QualityService(store, Settings(quality_dbip_enabled=False, quality_interval_seconds=1.0), client)
        svc.next_request = {k: 0.0 for k in svc.next_request}
        t1 = asyncio.create_task(svc.check("8.8.8.8"))
        await asyncio.wait_for(first_started.wait(), timeout=2.0)
        t1.cancel()
        with pytest.raises(asyncio.CancelledError):
            await t1
        # First query is still unwinding, yet inflight entry must already be detached so t2 succeeds cleanly.
        svc.next_request["ipinfo"] = 0.0
        t2 = asyncio.create_task(svc.check("8.8.8.8"))
        allow_unwind.set()
        res2 = await asyncio.wait_for(t2, timeout=2.0)
        assert res2["status"] == "passed"
        assert res2["providers"]["ipinfo"] == "passed"
        assert calls == 2


@pytest.mark.asyncio
async def test_b_s2_03_keyless_provider_403_uses_bounded_cooldown_not_permanent_lockout(tmp_path):
    store = Store(tmp_path)
    store.initialize()
    attempts = 0

    def handler(request: httpx.Request):
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            return httpx.Response(403)
        return httpx.Response(200, json={"ipAddress": "8.8.8.8", "countryCode": "US"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(handler)) as client:
        svc = QualityService(store, Settings(quality_dbip_enabled=True, quality_location_fallback=False), client)
        svc.next_request = {k: 0.0 for k in svc.next_request}
        r1 = await svc.check("8.8.8.8")
        assert r1["providers"]["dbip"] == "provider_auth"
        assert "dbip" not in svc.auth_failed_keys
        assert svc.cooldown["dbip"] > 0

        # While in cooldown, no upstream call is made.
        r2 = await svc.check("8.8.8.8")
        assert r2["providers"]["dbip"] == "provider_auth"
        assert attempts == 1

        # Once bounded cooldown expires, dbip recovers automatically without server restart.
        svc.cooldown["dbip"] = 0.0
        svc.next_request["dbip"] = 0.0
        r3 = await svc.check("8.8.8.8")
        assert r3["providers"]["dbip"] == "passed"
        assert attempts == 2


@pytest.mark.asyncio
async def test_b_s2_05_two_stage_cooperative_cancel_event_exits_without_deadlock(tmp_path):
    store = Store(tmp_path)
    store.initialize()
    store.set_settings({"app": Settings(cdn_concurrency=2, download_concurrency=2, two_stage_speedtest=True).model_dump()})
    ids = store.import_nodes([parse_one(f"192.0.2.{i}", "cdn") for i in range(1, 5)])["ids"]
    task_id = store.create_task("detect", {})
    cancel_event = asyncio.Event()
    started = asyncio.Event()

    async def probe(node, settings, level):
        started.set()
        await asyncio.sleep(0.05)
        return {"scope": "cdn:s", "level": "http", "status": "passed", "latency": 10.0,
                "speed": 10.0, "success_rate": 100, "jitter": 0.0, "score": 85.0,
                "data": {"samples": [{"success": True, "resolved_ip": node.host}]}}

    manager = TaskManager(store, probe=probe)
    progress = {"total": 0, "done": 0, "succeeded": 0, "failed": 0}
    detect_task = asyncio.create_task(manager.detect(
        task_id, {}, "cdn", "standard", store.get_settings_model(), cancel_event, ids, progress
    ))
    await asyncio.wait_for(started.wait(), timeout=2.0)
    # Trigger cooperative cancel_event ONLY (without cancelling detect_task itself).
    cancel_event.set()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(detect_task, timeout=2.0)
